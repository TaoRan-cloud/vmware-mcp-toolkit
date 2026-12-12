# -*- coding: utf-8 -*-
"""
第 800 轮系统化契约固化回归测试（零依赖，标准库 unittest）。

本轮真实缺陷修复（已落地到产品代码）：
  * 5 个数值 helper 静默截断非整数浮点（1.9→1）→ 统一拒绝非整数浮点
    （VM._safe_port / VMCli._positive / VMCli._nonneg_type /
     safe_rest_port / VMwareRest._port）
  * VMwareRest host 无校验 → http://evil / 端口 / 路径 / 空白 / 控制字符全拒绝
  * VMCli 所有 argv 参数无控制字符校验 → NUL 导致 subprocess ValueError 泄漏，
    统一在 _run 层拦截（VProbes Load 脚本正文 multiline 例外）
  * REST request path 未覆盖空格/控制字符 → 补齐，避免 InvalidURL 与端点篡改

系统性契约固化（每个断言锁定一个真实行为，防止未来回归）：
  * 数值 helper 的 bool/浮点/字符串/溢出/边界全矩阵
  * host 校验的 IPv4/IPv6/主机名/畸形输入矩阵
  * VMCli argv 控制字符矩阵（NUL/CR/LF/C0/DEL）+ 放行场景
  * REST 路径段的 ../ ? # 空格 控制字符 矩阵
  * Config 环境覆盖 / apply_config_defaults 边界契约

运行：python -m unittest tests.test_round800 -v
"""
import math
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vm_mcp
import vmware_ext
from vmware_ext import (VMCli, VMwareRest, safe_rest_port, _safe_host,
                        _as_int_exact)
from vmcore import VM, VMError


class TestSafePortNoFloatTruncation(unittest.TestCase):
    """VM._safe_port 不再静默截断非整数浮点（真实缺陷修复）。"""

    def test_float_fraction_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(80.9)

    def test_float_fraction_low_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(1.5)

    def test_float_integer_accepted(self):
        self.assertEqual(VM._safe_port(80.0), 80)

    def test_string_fraction_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port("80.9")

    def test_string_integer_accepted(self):
        self.assertEqual(VM._safe_port("443"), 443)

    def test_bool_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(True)

    def test_false_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(False)

    def test_zero_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(0)

    def test_65536_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(65536)

    def test_boundary_1(self):
        self.assertEqual(VM._safe_port(1), 1)

    def test_boundary_65535(self):
        self.assertEqual(VM._safe_port(65535), 65535)

    def test_nan_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(float("nan"))

    def test_inf_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(float("inf"))

    def test_huge_int_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(10 ** 400)

    def test_negative_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_port(-1)


class TestAsIntExact(unittest.TestCase):
    """vmware_ext._as_int_exact 严格整数转换（5 个 helper 的共用底座）。"""

    def test_plain_int(self):
        self.assertEqual(_as_int_exact(42, "x"), 42)

    def test_integer_string(self):
        self.assertEqual(_as_int_exact("42", "x"), 42)

    def test_negative_string(self):
        self.assertEqual(_as_int_exact("-3", "x"), -3)

    def test_integer_float_accepted(self):
        self.assertEqual(_as_int_exact(7.0, "x"), 7)

    def test_fraction_float_rejected(self):
        with self.assertRaises(ValueError):
            _as_int_exact(7.5, "x")

    def test_bool_true_rejected(self):
        with self.assertRaises(ValueError):
            _as_int_exact(True, "x")

    def test_bool_false_rejected(self):
        with self.assertRaises(ValueError):
            _as_int_exact(False, "x")

    def test_bad_string_rejected(self):
        with self.assertRaises(ValueError):
            _as_int_exact("abc", "x")

    def test_fraction_string_rejected(self):
        with self.assertRaises(ValueError):
            _as_int_exact("1.9", "x")

    def test_nan_rejected(self):
        with self.assertRaises(ValueError):
            _as_int_exact(float("nan"), "x")

    def test_inf_rejected(self):
        with self.assertRaises(ValueError):
            _as_int_exact(float("inf"), "x")

    def test_none_rejected(self):
        with self.assertRaises(ValueError):
            _as_int_exact(None, "x")

    def test_huge_int_preserved(self):
        # 大整数本身是合法 int，转换不应溢出（范围判断交给调用方）
        self.assertEqual(_as_int_exact(10 ** 100, "x"), 10 ** 100)

    def test_error_message_has_what(self):
        with self.assertRaisesRegex(ValueError, "myport"):
            _as_int_exact(1.5, "myport")


class TestSafeRestPortNoTruncation(unittest.TestCase):
    """safe_rest_port 拒绝非整数浮点。"""

    def test_fraction_rejected(self):
        with self.assertRaises(ValueError):
            safe_rest_port(8697.9)

    def test_integer_accepted(self):
        self.assertEqual(safe_rest_port(8697), 8697)

    def test_string_accepted(self):
        self.assertEqual(safe_rest_port("8697"), 8697)

    def test_zero_rejected(self):
        with self.assertRaises(ValueError):
            safe_rest_port(0)

    def test_too_big_rejected(self):
        with self.assertRaises(ValueError):
            safe_rest_port(70000)

    def test_bool_rejected(self):
        with self.assertRaises(ValueError):
            safe_rest_port(True)


class TestVMCliPositiveNoTruncation(unittest.TestCase):
    """VMCli._positive 拒绝非整数浮点（CPU/内存/磁盘数值）。"""

    def test_fraction_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._positive(4.9, "CPU 数")

    def test_integer_accepted(self):
        self.assertEqual(VMCli._positive(4, "CPU 数"), 4)

    def test_string_accepted(self):
        self.assertEqual(VMCli._positive("8", "cores"), 8)

    def test_zero_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._positive(0, "CPU 数")

    def test_negative_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._positive(-1, "CPU 数")

    def test_over_maximum_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._positive(5000, "CPU 数", 4096)

    def test_bool_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._positive(True, "CPU 数")

    def test_nan_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._positive(float("nan"), "CPU 数")


class TestVMCliNonnegTypeNoTruncation(unittest.TestCase):
    """VMCli._nonneg_type 拒绝非整数浮点（disk_type）。"""

    def test_fraction_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._nonneg_type(1.9)

    def test_zero_accepted(self):
        self.assertEqual(VMCli._nonneg_type(0), 0)

    def test_max_accepted(self):
        self.assertEqual(VMCli._nonneg_type(64), 64)

    def test_over_max_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._nonneg_type(65)

    def test_negative_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._nonneg_type(-1)

    def test_bool_rejected(self):
        with self.assertRaises(ValueError):
            VMCli._nonneg_type(True)


class TestVMwareRestPortNoTruncation(unittest.TestCase):
    """VMwareRest._port 拒绝非整数浮点。"""

    def test_fraction_rejected(self):
        with self.assertRaises(ValueError):
            VMwareRest._port(80.7, "port")

    def test_integer_accepted(self):
        self.assertEqual(VMwareRest._port(80, "port"), 80)

    def test_string_accepted(self):
        self.assertEqual(VMwareRest._port("8080", "port"), 8080)

    def test_zero_rejected(self):
        with self.assertRaises(ValueError):
            VMwareRest._port(0, "port")

    def test_too_big_rejected(self):
        with self.assertRaises(ValueError):
            VMwareRest._port(65536, "port")


class TestSafeHost(unittest.TestCase):
    """VMwareRest host 校验（SSRF / 畸形 URL 防护）。"""

    def test_ipv4_accepted(self):
        self.assertEqual(_safe_host("127.0.0.1"), "127.0.0.1")

    def test_hostname_accepted(self):
        self.assertEqual(_safe_host("localhost"), "localhost")

    def test_dashed_hostname_accepted(self):
        self.assertEqual(_safe_host("my-vm.host_1"), "my-vm.host_1")

    def test_ipv6_bracket_accepted(self):
        self.assertEqual(_safe_host("[::1]"), "[::1]")

    def test_whitespace_trimmed(self):
        self.assertEqual(_safe_host("  127.0.0.1  "), "127.0.0.1")

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("")

    def test_none_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host(None)

    def test_int_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host(123)

    def test_scheme_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("http://evil.com")

    def test_https_scheme_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("https://127.0.0.1")

    def test_port_appended_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("127.0.0.1:9999")

    def test_path_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("127.0.0.1/api")

    def test_backslash_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("a\\b")

    def test_space_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("a b")

    def test_newline_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("a\nb")

    def test_tab_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("a\tb")

    def test_nul_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("a\x00b")

    def test_bad_ipv6_rejected(self):
        with self.assertRaises(ValueError):
            _safe_host("[::1]extra")

    def test_scheme_error_mentions_scheme(self):
        with self.assertRaisesRegex(ValueError, "scheme"):
            _safe_host("http://x")


class TestVMwareRestInitHostValidation(unittest.TestCase):
    """VMwareRest 构造函数对 host 的校验生效。"""

    def test_default_host_ok(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            r = VMwareRest(port=8697)
            self.assertEqual(r.host, "127.0.0.1")

    def test_env_host_scheme_rejected(self):
        with mock.patch.dict("os.environ", {"VMREST_HOST": "http://evil"}, clear=True):
            with self.assertRaises(ValueError):
                VMwareRest(port=8697)

    def test_env_host_ok(self):
        with mock.patch.dict("os.environ", {"VMREST_HOST": "10.0.0.5"}, clear=True):
            r = VMwareRest(port=8697)
            self.assertEqual(r.host, "10.0.0.5")

    def test_base_url_shape(self):
        r = VMwareRest(host="192.168.1.9", port=8697)
        self.assertEqual(r.base, "http://192.168.1.9:8697/api")


class _FakeCompleted:
    returncode = 0
    stdout = ""
    stderr = ""


def _fake_run_factory(captured):
    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return _FakeCompleted()
    return fake_run


class TestVMCliArgvControlChars(unittest.TestCase):
    """VMCli argv 参数控制字符拦截（NUL 曾导致 subprocess ValueError 泄漏）。"""

    def setUp(self):
        self._orig_avail = VMCli.available
        self._orig_run = vmware_ext.subprocess.run
        VMCli.available = property(lambda self: True)
        self.captured = {}
        vmware_ext.subprocess.run = _fake_run_factory(self.captured)
        self.cli = VMCli(vmcli_path="/fake/vmcli.exe", vmx="/fake/x.vmx")

    def tearDown(self):
        VMCli.available = self._orig_avail
        vmware_ext.subprocess.run = self._orig_run

    # ---- NUL ----
    def test_config_set_key_nul(self):
        r = self.cli.config_set("k\x00evil", "v")
        self.assertFalse(r["ok"])
        self.assertIn("NUL", r["error"])

    def test_config_set_value_nul(self):
        r = self.cli.config_set("k", "v\x00evil")
        self.assertFalse(r["ok"])

    def test_nic_network_nul(self):
        r = self.cli.nic_set_network("label", "name\x00x")
        self.assertFalse(r["ok"])

    def test_nic_device_nul(self):
        r = self.cli.nic_set_device("label", "dev\x00x")
        self.assertFalse(r["ok"])

    def test_hgfs_name_nul(self):
        r = self.cli.hgfs_set_name("label", "name\x00x")
        self.assertFalse(r["ok"])

    def test_hgfs_path_nul(self):
        r = self.cli.hgfs_set_path("label", "C:\\p\x00th")
        self.assertFalse(r["ok"])

    def test_template_create_path_nul(self):
        r = self.cli.template_create("/p\x00ath", "name")
        self.assertFalse(r["ok"])

    def test_template_create_name_nul(self):
        r = self.cli.template_create("/path", "na\x00me")
        self.assertFalse(r["ok"])

    def test_vm_create_name_nul(self):
        r = self.cli.vm_create("na\x00me", "/dir")
        self.assertFalse(r["ok"])

    def test_vm_create_dir_nul(self):
        r = self.cli.vm_create("name", "/di\x00r")
        self.assertFalse(r["ok"])

    def test_snapshot_take_nul(self):
        r = self.cli.snapshot_take("snap\x00x")
        self.assertFalse(r["ok"])

    def test_snapshot_revert_nul(self):
        r = self.cli.snapshot_revert("uid\x00x")
        self.assertFalse(r["ok"])

    def test_mks_screenshot_nul(self):
        r = self.cli.mks_screenshot("file\x00.png")
        self.assertFalse(r["ok"])

    def test_disk_create_path_nul(self):
        r = self.cli.disk_create("/di\x00sk", 10)
        self.assertFalse(r["ok"])

    def test_disk_extend_label_nul(self):
        r = self.cli.disk_extend("lab\x00el", 10)
        self.assertFalse(r["ok"])

    def test_config_key_nul_never_reaches_subprocess(self):
        self.cli.config_set("k\x00evil", "v")
        self.assertNotIn("cmd", self.captured)

    # ---- 换行 / 回车 ----
    def test_config_value_newline(self):
        r = self.cli.config_set("k", "v\nline2")
        self.assertFalse(r["ok"])
        self.assertIn("U+000A", r["error"])

    def test_nic_network_carriage_return(self):
        r = self.cli.nic_set_network("label", "name\rx")
        self.assertFalse(r["ok"])
        self.assertIn("U+000D", r["error"])

    def test_snapshot_name_tab(self):
        r = self.cli.snapshot_take("snap\tx")
        self.assertFalse(r["ok"])

    def test_vm_create_newline(self):
        r = self.cli.vm_create("na\nme", "/dir")
        self.assertFalse(r["ok"])

    # ---- C0 / DEL / C1 ----
    def test_snapshot_soh(self):
        r = self.cli.snapshot_take("snap\x01evil")
        self.assertFalse(r["ok"])
        self.assertIn("U+0001", r["error"])

    def test_config_value_del(self):
        r = self.cli.config_set("k", "v\x7fx")
        self.assertFalse(r["ok"])

    def test_config_value_c1(self):
        r = self.cli.config_set("k", "v\x9fx")
        self.assertFalse(r["ok"])

    # ---- 正常值放行 ----
    def test_config_set_normal_ok(self):
        r = self.cli.config_set("memsize", "4096")
        self.assertTrue(r["ok"])

    def test_windows_path_backslash_ok(self):
        r = self.cli.hgfs_set_path("label", "C:\\Users\\share")
        self.assertTrue(r["ok"])

    def test_path_with_space_ok(self):
        r = self.cli.hgfs_set_path("label", "C:\\Program Files\\share")
        self.assertTrue(r["ok"])

    def test_vprobes_script_multiline_ok(self):
        r = self.cli.vprobes_load("line1\nline2\r\nline3")
        self.assertTrue(r["ok"])

    def test_vprobes_script_tab_ok(self):
        r = self.cli.vprobes_load("\tprobe { x }")
        self.assertTrue(r["ok"])

    def test_vprobes_script_nul_still_rejected(self):
        r = self.cli.vprobes_load("line1\x00line2")
        self.assertFalse(r["ok"])

    def test_vprobes_script_c0_still_rejected(self):
        r = self.cli.vprobes_load("line1\x01line2")
        self.assertFalse(r["ok"])

    def test_numeric_args_pass(self):
        r = self.cli.chipset_set_cpu(4)
        self.assertTrue(r["ok"])

    def test_bool_args_pass(self):
        r = self.cli.nic_set_present("label", True)
        self.assertTrue(r["ok"])

    def test_error_has_module_command(self):
        r = self.cli.config_set("k\x00x", "v")
        self.assertIn("ConfigParams/SetEntry", r["error"])


class TestRestPathValidation(unittest.TestCase):
    """REST request path 覆盖空格/控制字符拦截。"""

    def setUp(self):
        self.rest = VMwareRest(host="127.0.0.1", port=8697)

    def _check(self, path):
        return self.rest.request("GET", path, autostart=False)

    def test_dotdot_rejected(self):
        self.assertFalse(self._check("/vms/id/../other")["ok"])

    def test_dot_segment_rejected(self):
        self.assertFalse(self._check("/vms/./id")["ok"])

    def test_query_rejected(self):
        self.assertFalse(self._check("/vms/id?x=1")["ok"])

    def test_fragment_rejected(self):
        self.assertFalse(self._check("/vms/id#x")["ok"])

    def test_backslash_rejected(self):
        self.assertFalse(self._check("/vms/a\\b")["ok"])

    def test_space_rejected(self):
        self.assertFalse(self._check("/vms/a b")["ok"])

    def test_tab_rejected(self):
        self.assertFalse(self._check("/vms/a\tb")["ok"])

    def test_newline_rejected(self):
        self.assertFalse(self._check("/vms/a\nb")["ok"])

    def test_nul_rejected(self):
        self.assertFalse(self._check("/vms/a\x00b")["ok"])

    def test_del_rejected(self):
        self.assertFalse(self._check("/vms/a\x7fb")["ok"])

    def test_no_leading_slash_rejected(self):
        self.assertFalse(self._check("vms/id")["ok"])

    def test_non_string_rejected(self):
        self.assertFalse(self._check(None)["ok"])

    def test_error_mentions_illegal_path(self):
        self.assertIn("非法 REST 路径", self._check("/vms/a b")["error"])


class TestOutputGovernanceContracts(unittest.TestCase):
    """输出治理契约固化（防止未来回归）。"""

    def setUp(self):
        # 其他测试可能把 MAX_TEXT 调到 200 万；这里固定为默认值，避免耦合。
        self._old_max = vm_mcp.MAX_TEXT
        vm_mcp.MAX_TEXT = 18000

    def tearDown(self):
        vm_mcp.MAX_TEXT = self._old_max

    def test_clip_short_unchanged(self):
        self.assertEqual(vm_mcp._clip("hello"), "hello")

    def test_clip_long_has_ellipsis(self):
        out = vm_mcp._clip("a" * 50000)
        self.assertIn("省略", out)
        self.assertLess(len(out), 20000)

    def test_clip_with_job_gives_hint(self):
        out = vm_mcp._clip("a" * 50000, "j123")
        self.assertIn("vm_result", out)
        self.assertIn("j123", out)

    def test_clip_surrogate_safe(self):
        out = vm_mcp._clip("\ud800bad")
        self.assertIsInstance(out, str)

    def test_safe_cut_odd_backslash(self):
        self.assertEqual(vm_mcp._safe_cut("abc\\"), "abc")

    def test_safe_cut_even_backslash(self):
        self.assertEqual(vm_mcp._safe_cut("abc\\\\"), "abc\\\\")

    def test_is_error_preview_false(self):
        self.assertFalse(vm_mcp._is_error({"ok": False, "preview": True}))

    def test_is_error_fail_true(self):
        self.assertTrue(vm_mcp._is_error({"ok": False}))

    def test_is_error_ok_false(self):
        self.assertFalse(vm_mcp._is_error({"ok": True}))

    def test_is_error_none_true(self):
        self.assertTrue(vm_mcp._is_error(None))

    def test_text_non_string_coerced(self):
        r = vm_mcp._text(123)
        self.assertEqual(r["content"][0]["text"], "123")


class TestConfigContracts(unittest.TestCase):
    """Config / apply_config_defaults 边界契约固化。"""

    def test_mcp_max_text_huge_capped(self):
        old = vm_mcp.MAX_TEXT
        try:
            vm_mcp.apply_config_defaults({"mcp_max_text": 10 ** 20})
            self.assertEqual(vm_mcp.MAX_TEXT, vm_mcp._MAX_CONFIG_TEXT)
        finally:
            vm_mcp.MAX_TEXT = old

    def test_mcp_max_text_negative_floor(self):
        old = vm_mcp.MAX_TEXT
        try:
            vm_mcp.apply_config_defaults({"mcp_max_text": -5})
            self.assertGreaterEqual(vm_mcp.MAX_TEXT, 200)
        finally:
            vm_mcp.MAX_TEXT = old

    def test_mcp_max_text_inf_default(self):
        old = vm_mcp.MAX_TEXT
        try:
            vm_mcp.apply_config_defaults({"mcp_max_text": float("inf")})
            self.assertEqual(vm_mcp.MAX_TEXT, 18000)
        finally:
            vm_mcp.MAX_TEXT = old

    def test_mcp_max_text_nan_default(self):
        old = vm_mcp.MAX_TEXT
        try:
            vm_mcp.apply_config_defaults({"mcp_max_text": float("nan")})
            self.assertEqual(vm_mcp.MAX_TEXT, 18000)
        finally:
            vm_mcp.MAX_TEXT = old

    def test_mcp_max_text_none_default(self):
        old = vm_mcp.MAX_TEXT
        try:
            vm_mcp.apply_config_defaults({"mcp_max_text": None})
            self.assertEqual(vm_mcp.MAX_TEXT, 18000)
        finally:
            vm_mcp.MAX_TEXT = old

    def test_is_finite_huge_int(self):
        self.assertTrue(vm_mcp._is_finite_number(10 ** 400))

    def test_is_finite_float_inf(self):
        self.assertFalse(vm_mcp._is_finite_number(float("inf")))

    def test_is_finite_bool(self):
        self.assertFalse(vm_mcp._is_finite_number(True))

    def test_is_finite_string(self):
        self.assertFalse(vm_mcp._is_finite_number("5"))


class TestRetrySafeMethodsContract(unittest.TestCase):
    """写操作不自动重试的契约固化（避免重复克隆/删除）。"""

    def test_get_is_retry_safe(self):
        self.assertIn("GET", vmware_ext._RETRY_SAFE_METHODS)

    def test_post_not_retry_safe(self):
        self.assertNotIn("POST", vmware_ext._RETRY_SAFE_METHODS)

    def test_put_not_retry_safe(self):
        self.assertNotIn("PUT", vmware_ext._RETRY_SAFE_METHODS)

    def test_delete_not_retry_safe(self):
        self.assertNotIn("DELETE", vmware_ext._RETRY_SAFE_METHODS)


if __name__ == "__main__":
    unittest.main()
