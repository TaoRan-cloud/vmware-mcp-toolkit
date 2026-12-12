# -*- coding: utf-8 -*-
"""
第 1200 轮系统化契约固化回归测试（零依赖，标准库 unittest）。

本轮真实缺陷修复（已落地到产品代码）——控制字符一致性 + 确认预览脱敏：
  1. _require_confirm 的预览 would_do 直接回显用户文本（变量名/快照名/写变量的值），
     若文本恰好等于配置凭据则明文泄露 → 改实例方法 + 出口 _redact。
  2. _safe_vmrun_arg（快照名等）只拦 ord<32，放行 DEL(0x7F)，且无长度上限 →
     统一 _has_ctl 拦 C0+DEL，加 max_len=1024。
  3. _safe_child_name（job/文件名）漏拦 DEL → 复用 _has_ctl。
  4. REST request path 校验漏 C1/NBSP/零宽/方向字符，导致 urllib 抛
     UnicodeEncodeError 被误报成"REST 不可用（探测模式）" → 专用正则入口友好拒绝。
  5. _safe_action 无长度上限，超长值在"不支持的操作：{action}"里撑爆响应 → max_len=128。
  6. _safe_variable_scope/protocol 白名单字段错误回显完整超长值 → _brief 截断。

系统性契约固化（每个断言锁定一个真实行为，防止未来回归）：
  * _has_ctl / _brief 全类型边界矩阵
  * confirm 预览脱敏（多操作/多凭据/幂等/无凭据无回归）
  * 三类 helper 的 DEL/C0/C1/Unicode 控制/长度一致性矩阵
  * REST path 危险字符矩阵（含友好的错误信息契约）
  * scope/action 长度上限与错误回显截断

运行：python -m unittest tests.test_round1200 -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vmcore import Config, VM, VMError, _has_ctl, _brief
from vmware_ext import VMwareRest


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


class P:
    returncode = 0
    stdout = ""
    stderr = ""


# ---------------------------------------------------------------------------
# 1. _has_ctl 统一控制字符判定
# ---------------------------------------------------------------------------
class TestHasCtl(unittest.TestCase):
    """_has_ctl 是 C0+DEL 判定的单一真相源。"""

    def test_empty_false(self):
        self.assertFalse(_has_ctl(""))

    def test_plain_false(self):
        self.assertFalse(_has_ctl("hello world 中文"))

    def test_nul_true(self):
        self.assertTrue(_has_ctl("a\x00b"))

    def test_tab_true(self):
        self.assertTrue(_has_ctl("a\tb"))

    def test_newline_true(self):
        self.assertTrue(_has_ctl("a\nb"))

    def test_cr_true(self):
        self.assertTrue(_has_ctl("a\rb"))

    def test_del_true(self):
        # 本轮核心：DEL 过去在部分 helper 被放行
        self.assertTrue(_has_ctl("a\x7fb"))

    def test_del_only_true(self):
        self.assertTrue(_has_ctl("\x7f"))

    def test_c1_false(self):
        # C1 由单独的 Unicode 正则处理，_has_ctl 只管 C0+DEL
        self.assertFalse(_has_ctl("a\x80b"))

    def test_nbsp_false(self):
        self.assertFalse(_has_ctl("a\u00a0b"))

    def test_fullwidth_false(self):
        self.assertFalse(_has_ctl("a／b"))

    def test_high_unicode_false(self):
        self.assertFalse(_has_ctl("密码秘密😀"))

    def test_c0_boundary_31_true(self):
        self.assertTrue(_has_ctl("\x1f"))

    def test_c0_boundary_32_false(self):
        self.assertFalse(_has_ctl(" "))

    def test_del_boundary_126_false(self):
        self.assertFalse(_has_ctl("~"))

    def test_del_boundary_127_true(self):
        self.assertTrue(_has_ctl("\x7f"))


# ---------------------------------------------------------------------------
# 2. _brief 错误信息安全截断
# ---------------------------------------------------------------------------
class TestBrief(unittest.TestCase):
    """_brief 防止超长用户输入撑爆错误响应。"""

    def test_short_unchanged(self):
        self.assertEqual(_brief("abc"), "'abc'")

    def test_empty(self):
        self.assertEqual(_brief(""), "''")

    def test_none(self):
        self.assertEqual(_brief(None), "None")

    def test_int(self):
        self.assertEqual(_brief(123), "123")

    def test_bool(self):
        self.assertEqual(_brief(True), "True")

    def test_list(self):
        self.assertEqual(_brief([1, 2]), "[1, 2]")

    def test_dict(self):
        self.assertEqual(_brief({"k": "v"}), "{'k': 'v'}")

    def test_exact_limit(self):
        # repr 含首尾引号（+2），所以 118 字符的 repr 恰好 120 = limit，不截断
        s = "a" * 118
        self.assertEqual(_brief(s), repr(s))

    def test_over_limit_truncated(self):
        out = _brief("a" * 100000)
        self.assertLess(len(out), 200)

    def test_over_limit_has_marker(self):
        out = _brief("a" * 100000)
        self.assertIn("共", out)

    def test_over_limit_has_count(self):
        out = _brief("a" * 100000)
        self.assertIn("100000 字符", out)

    def test_custom_limit(self):
        out = _brief("abcdefghij", limit=5)
        self.assertLessEqual(len(out), 40)

    def test_special_char_escaped(self):
        out = _brief("a\nb")
        self.assertIn("\\n", out)

    def test_unicode(self):
        self.assertEqual(_brief("中文"), "'中文'")


# ---------------------------------------------------------------------------
# 3. confirm 预览脱敏（本轮核心缺陷 1）
# ---------------------------------------------------------------------------
class TestConfirmRedaction(unittest.TestCase):
    """确认预览 would_do 出口统一脱敏。"""

    def setUp(self):
        self.vm = make_vm(
            guest={"user": "guestuser01", "password": "GUEST_SECRET_PW"},
            http={"host": "127.0.0.1", "port": 8080, "path": "/vmmcp/",
                  "token": "HTTP_SECRET_TOKEN"},
        )

    def test_variable_write_value_redacted(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("k", "GUEST_SECRET_PW", confirm=False)
            self.assertNotIn("GUEST_SECRET_PW", r["would_do"])

    def test_variable_write_value_masked(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("k", "GUEST_SECRET_PW", confirm=False)
            self.assertIn("***", r["would_do"])

    def test_variable_write_name_redacted(self):
        # 变量名恰好等于凭据
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("GUEST_SECRET_PW", "v", confirm=False)
            self.assertNotIn("GUEST_SECRET_PW", r["would_do"])

    def test_snapshot_revert_name_redacted(self):
        r = self.vm.snapshot_revert("GUEST_SECRET_PW", confirm=False)
        self.assertNotIn("GUEST_SECRET_PW", str(r))

    def test_snapshot_delete_name_redacted(self):
        r = self.vm.snapshot_delete("GUEST_SECRET_PW", confirm=False)
        self.assertNotIn("GUEST_SECRET_PW", str(r))

    def test_device_switch_name_redacted(self):
        r = self.vm.device_switch("GUEST_SECRET_PW", confirm=False)
        self.assertNotIn("GUEST_SECRET_PW", str(r))

    def test_message_also_redacted(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("k", "HTTP_SECRET_TOKEN", confirm=False)
            self.assertNotIn("HTTP_SECRET_TOKEN", r["message"])

    def test_preview_flag_intact(self):
        r = self.vm.snapshot_revert("x", confirm=False)
        self.assertTrue(r.get("preview"))
        self.assertFalse(r.get("ok"))

    def test_confirm_true_passes(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("k", "v", confirm=True)
            self.assertFalse(r.get("preview"))

    def test_confirm_string_true_passes(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("k", "v", confirm="true")
            self.assertFalse(r.get("preview"))

    def test_confirm_string_false_preview(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("k", "v", confirm="false")
            self.assertTrue(r.get("preview"))

    def test_normal_text_unchanged(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("k", "harmless-value", confirm=False)
            self.assertIn("harmless-value", r["would_do"])

    def test_no_credentials_no_mask(self):
        vm = make_vm()
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = vm.variable_write("k", "plain", confirm=False)
            self.assertIn("plain", r["would_do"])
            self.assertNotIn("***", r["would_do"])


class TestConfirmRedactionExotic(unittest.TestCase):
    """confirm 脱敏的边界与类型鲁棒性。"""

    def setUp(self):
        self.vm = make_vm(guest={"user": "u", "password": "SECRETPW123"})

    def test_substring_in_longer_text(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.variable_write("k", "prefix-SECRETPW123-suffix", confirm=False)
            self.assertNotIn("SECRETPW123", r["would_do"])
            self.assertIn("prefix-", r["would_do"])

    def test_base64_credential_redacted(self):
        # base64 派生只针对 REST 凭据（user:password），不是任意 guest 密码
        import base64
        import os
        with mock.patch.dict(os.environ, {"VMREST_USERNAME": "restuser",
                                          "VMREST_PASSWORD": "RESTSECRETPW"}):
            vm = make_vm(guest={"user": "u", "password": "SECRETPW123"})
            b64 = base64.b64encode(b"restuser:RESTSECRETPW").decode()
            with mock.patch("vmcore.subprocess.run", return_value=P()):
                r = vm.variable_write("k", b64, confirm=False)
                self.assertNotIn(b64, r["would_do"])

    def test_idempotent(self):
        once = self.vm._redact("x SECRETPW123 y")
        twice = self.vm._redact(once)
        self.assertEqual(once, twice)

    def test_non_string_would_do(self):
        gate = self.vm._require_confirm(12345, False)
        self.assertIn("12345", gate["would_do"])

    def test_none_would_do(self):
        gate = self.vm._require_confirm(None, False)
        self.assertIsInstance(gate["would_do"], str)

    def test_dict_would_do(self):
        gate = self.vm._require_confirm({"k": "v"}, False)
        self.assertIn("k", gate["would_do"])


# ---------------------------------------------------------------------------
# 4. _safe_vmrun_arg 的 DEL 拦截与长度上限（缺陷 2）
# ---------------------------------------------------------------------------
class TestSafeVmrunArg(unittest.TestCase):
    """拼给 vmrun 的文字参数一致性。"""

    def test_normal(self):
        self.assertEqual(VM._safe_vmrun_arg("snap1", "name"), "snap1")

    def test_stripped(self):
        self.assertEqual(VM._safe_vmrun_arg("  snap1  ", "name"), "snap1")

    def test_empty_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("", "name")

    def test_whitespace_only_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("   ", "name")

    def test_non_string_rejected(self):
        for v in (123, None, True, [], {}):
            with self.subTest(v=v), self.assertRaises(VMError):
                VM._safe_vmrun_arg(v, "name")

    def test_nul_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a\x00b", "name")

    def test_tab_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a\tb", "name")

    def test_del_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a\x7fb", "name")

    def test_c1_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a\x80b", "name")

    def test_zwsp_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a\u200bb", "name")

    def test_nbsp_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a\u00a0b", "name")

    def test_fullwidth_slash_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a／b", "name")

    def test_len_1024_ok(self):
        VM._safe_vmrun_arg("a" * 1024, "name")

    def test_len_1025_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a" * 1025, "name")

    def test_len_100000_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a" * 100000, "name")

    def test_custom_max_len(self):
        with self.assertRaises(VMError):
            VM._safe_vmrun_arg("a" * 11, "name", max_len=10)

    def test_chinese_ok(self):
        self.assertEqual(VM._safe_vmrun_arg("快照一", "name"), "快照一")


class TestSnapshotNameValidation(unittest.TestCase):
    """snapshot_* 系列走 _safe_vmrun_arg 的集成验证。"""

    def setUp(self):
        self.vm = make_vm()

    def test_snapshot_create_del_rejected(self):
        with self.assertRaises(VMError):
            self.vm.snapshot_create("a\x7fb")

    def test_snapshot_create_long_rejected(self):
        with self.assertRaises(VMError):
            self.vm.snapshot_create("a" * 100000)

    def test_snapshot_create_normal(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.snapshot_create("snap1")
            self.assertTrue(r["ok"])

    def test_snapshot_revert_del_rejected(self):
        with self.assertRaises(VMError):
            self.vm.snapshot_revert("a\x7fb", confirm=True)

    def test_snapshot_delete_del_rejected(self):
        with self.assertRaises(VMError):
            self.vm.snapshot_delete("a\x7fb", confirm=True)


# ---------------------------------------------------------------------------
# 5. _safe_child_name DEL 拦截 + _safe_text 一致性（缺陷 3）
# ---------------------------------------------------------------------------
class TestSafeChildNameConsistency(unittest.TestCase):
    """job/文件名校验与文本校验的 DEL 口径一致。"""

    def test_del_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_child_name("a\x7fb")

    def test_nul_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_child_name("a\x00b")

    def test_tab_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_child_name("a\tb")

    def test_normal_ok(self):
        self.assertEqual(VM._safe_child_name("report.txt"), "report.txt")

    def test_chinese_ok(self):
        self.assertEqual(VM._safe_child_name("报告.txt"), "报告.txt")

    def test_traversal_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_child_name("../escape")

    def test_reserved_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_child_name("CON")

    def test_safe_text_del_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_text("a\x7fb", "x")

    def test_safe_text_tab_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_text("a\tb", "x")

    def test_safe_text_c1_rejected(self):
        # _safe_text 的 C1 由 Unicode 正则拦截
        with self.assertRaises(VMError):
            VM._safe_text("a\x80b", "x")

    def test_three_helpers_agree_on_del(self):
        # 三个 helper 对 DEL 必须一致拒绝
        for fn in (
            lambda: VM._safe_vmrun_arg("a\x7fb", "x"),
            lambda: VM._safe_child_name("a\x7fb"),
            lambda: VM._safe_text("a\x7fb", "x"),
        ):
            with self.subTest(fn=fn), self.assertRaises(VMError):
                fn()


class TestSubmitJobNameValidation(unittest.TestCase):
    """submit(name=...) 走 _safe_child_name 的集成验证。"""

    def setUp(self):
        self.vm = make_vm()

    def test_job_name_del_rejected(self):
        with self.assertRaises(VMError):
            self.vm.submit("echo x", name="a\x7fb")

    def test_job_name_tab_rejected(self):
        with self.assertRaises(VMError):
            self.vm.submit("echo x", name="a\tb")

    def test_job_name_normal(self):
        with mock.patch.object(self.vm, "ensure_layout"):
            with mock.patch.object(self.vm, "_write_text_atomic"):
                job = self.vm.submit("echo x", name="myjob1")
                self.assertEqual(job, "myjob1")


# ---------------------------------------------------------------------------
# 6. REST path Unicode 危险字符友好拒绝（缺陷 4）
# ---------------------------------------------------------------------------
class TestRestPathUnicodeRejection(unittest.TestCase):
    """REST path 危险字符必须在入口友好拒绝，不能泄漏 UnicodeEncodeError。"""

    def setUp(self):
        self.rest = VMwareRest(host="127.0.0.1", port=8697)

    def _err(self, path):
        return str(self.rest.request("GET", path, autostart=False).get("error", ""))

    def test_del_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\x7fb"))

    def test_c1_80_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\x80b"))

    def test_c1_9f_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\x9fb"))

    def test_nbsp_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\u00a0b"))

    def test_fullwidth_slash_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a／b"))

    def test_fullwidth_backslash_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a＼b"))

    def test_zwsp_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\u200bb"))

    def test_lre_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\u202eb"))

    def test_bom_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\ufeffb"))

    def test_tab_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\tb"))

    def test_newline_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a\nb"))

    def test_no_unicode_error_leak(self):
        for ch in ("\x80", "\x7f", "\u00a0", "\u200b", "\u202e"):
            with self.subTest(ch=ch):
                self.assertNotIn("UnicodeEncodeError", self._err("/vms/a" + ch + "b"))

    def test_question_mark_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a?b"))

    def test_hash_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a#b"))

    def test_dotdot_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/../x"))

    def test_space_friendly(self):
        self.assertIn("非法 REST 路径", self._err("/vms/a b"))

    def test_non_string_friendly(self):
        self.assertIn("非法 REST 路径", self._err(123))

    def test_no_leading_slash_friendly(self):
        self.assertIn("非法 REST 路径", self._err("vms/x"))

    def test_normal_path_not_rejected_locally(self):
        # 正常路径不会触发本地校验拒绝（会继续到网络层，错误是 URLError 而非"非法路径"）
        self.assertNotIn("非法 REST 路径", self._err("/vms/ok-id"))


# ---------------------------------------------------------------------------
# 7. _safe_action 长度上限 + 错误回显（缺陷 5）
# ---------------------------------------------------------------------------
class TestSafeActionBounded(unittest.TestCase):
    """action/group 分派参数长度有界。"""

    def test_normal(self):
        self.assertEqual(VM._safe_action(" start ", "action"), "start")

    def test_lowercased(self):
        self.assertEqual(VM._safe_action("START", "action"), "start")

    def test_empty_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_action("", "action")

    def test_non_string_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_action(123, "action")

    def test_len_128_ok(self):
        VM._safe_action("a" * 128, "action")

    def test_len_129_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_action("a" * 129, "action")

    def test_len_100000_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_action("a" * 100000, "action")

    def test_power_big_action_short_error(self):
        vm = make_vm()
        try:
            vm.power("a" * 100000)
            self.fail("应抛 VMError")
        except VMError as e:
            self.assertLess(len(str(e)), 200)

    def test_power_normal_action(self):
        vm = make_vm()
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = vm.power("status")
            self.assertIsInstance(r, dict)


# ---------------------------------------------------------------------------
# 8. scope/protocol 错误回显截断（缺陷 6）
# ---------------------------------------------------------------------------
class TestWhitelistErrorTruncation(unittest.TestCase):
    """白名单字段错误回显不能撑爆响应。"""

    def setUp(self):
        self.vm = make_vm()

    def test_scope_runtime_ok(self):
        self.assertEqual(VM._safe_variable_scope("runtimeConfig"), "runtimeConfig")

    def test_scope_global_ok(self):
        self.assertEqual(VM._safe_variable_scope("globalConfig"), "globalConfig")

    def test_scope_strip(self):
        self.assertEqual(VM._safe_variable_scope(" runtimeConfig "), "runtimeConfig")

    def test_scope_bogus_rejected(self):
        with self.assertRaises(VMError):
            VM._safe_variable_scope("bogus")

    def test_scope_big_short_error(self):
        try:
            VM._safe_variable_scope("a" * 100000)
            self.fail("应抛 VMError")
        except VMError as e:
            self.assertLess(len(str(e)), 200)

    def test_scope_big_has_count(self):
        try:
            VM._safe_variable_scope("a" * 100000)
        except VMError as e:
            self.assertIn("100000 字符", str(e))

    def test_variable_read_big_scope_short_error(self):
        try:
            self.vm.variable_read("k", "a" * 100000)
            self.fail("应抛 VMError")
        except VMError as e:
            self.assertLess(len(str(e)), 200)

    def test_port_forward_big_proto_short_error(self):
        try:
            self.vm.port_forward_set("vmnet8", "a" * 100000, 80, "1.2.3.4", 80)
            self.fail("应抛 VMError")
        except VMError as e:
            self.assertLess(len(str(e)), 200)

    def test_port_forward_proto_tcp_ok(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm.port_forward_set("vmnet8", "TCP", 8080, "1.2.3.4", 80, confirm=True)
            self.assertIn("ok", r)


# ---------------------------------------------------------------------------
# 9. MCP 层端到端：确认预览不泄露（跨层契约）
# ---------------------------------------------------------------------------
class TestMCPConfirmPreviewRedaction(unittest.TestCase):
    """通过 MCP call_tool 的确认预览也不能泄露凭据。"""

    def setUp(self):
        import vm_mcp
        self.vm_mcp = vm_mcp
        self.vm = make_vm(
            guest={"user": "u", "password": "GUEST_SECRET_PW"})

    def test_vm_snapshot_revert_preview(self):
        r = self.vm_mcp.call_tool(
            self.vm, "vm_snapshot",
            {"action": "revert", "name": "GUEST_SECRET_PW"})
        text = json.dumps(r, ensure_ascii=False)
        self.assertNotIn("GUEST_SECRET_PW", text)

    def test_vm_variable_write_preview(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm_mcp.call_tool(
                self.vm, "vm_variable",
                {"action": "write", "name": "k", "value": "GUEST_SECRET_PW"})
            text = json.dumps(r, ensure_ascii=False)
            self.assertNotIn("GUEST_SECRET_PW", text)

    def test_confirm_flag_skips_preview(self):
        with mock.patch("vmcore.subprocess.run", return_value=P()):
            r = self.vm_mcp.call_tool(
                self.vm, "vm_variable",
                {"action": "write", "name": "k", "value": "v", "confirm": True})
            text = json.dumps(r, ensure_ascii=False)
            self.assertNotIn("[预览]", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
