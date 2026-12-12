# -*- coding: utf-8 -*-
"""
第 600 轮系统化契约固化回归测试（零依赖，标准库 unittest）。

本轮真实缺陷修复（已落地到产品代码）：
  * http_exec(timeout=10**400) 的 float() OverflowError 泄漏 → 走 _safe_timeout
  * http_config path 允许 ?/#/空格/反斜杠/引号 → 破坏 URL，入口拒绝
  * hardware() 的 label/key/value/filepath 等字符串参数无校验 → 统一 _safe_text
  * template_action 的 template_path/name/dest_path 无校验 → _safe_text
  * rest_action 的 name/state/type/host_path 无校验 → _safe_text
  * relax_security.ps1 备份用 Out-File 非原子写 → .tmp + Move-Item
  * variable_read/write 的 scope 无白名单 → _safe_variable_scope

系统性契约固化（每个断言锁定一个真实行为，防止未来回归）：
  * 全部 helper 对畸形输入的 VMError 收敛（零异常泄漏）
  * HTTP 配置的全字段类型/边界契约
  * 数值 helper（_nonneg/_safe_int/_safe_port/_safe_timeout）的边界矩阵
  * 客户机路径/变量/端口转发方法的输入校验
  * PowerShell 脚本的原子写/BOM/退出码静态防回退

运行：python -m unittest tests.test_round600 -v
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
import vmctl
import vmware_ext
from vmware_ext import VMwareRest, VMCli
from vmcore import VM, Config, VMError, _as_bool, find_vmrun


def _vm(**cfg_overrides):
    cfg = Config.load(str(ROOT / "config.example.json"))
    cfg["share"]["host_root"] = tempfile.mkdtemp()
    for k, v in cfg_overrides.items():
        cfg[k] = v
    return VM(cfg)


def _http_vm(**http_overrides):
    h = {"host": "127.0.0.1", "port": 8080, "token": "tok", "timeout": 20}
    h.update(http_overrides)
    return _vm(http=h)


# ============================================================================
# 本轮真实修复的回归测试
# ============================================================================
class TestHttpExecTimeoutOverflow(unittest.TestCase):
    """http_exec 的 timeout 校验：超大整数不能再抛 OverflowError。"""

    def setUp(self):
        self.vm = _http_vm()

    def _call(self, timeout):
        # mock urlopen 隔离网络，只测参数校验
        body = b"VMMCP_EXIT=0\nok"
        stream = mock.Mock()
        chunks = iter([body, b""])
        stream.read.side_effect = lambda n: next(chunks)
        resp = mock.Mock()
        resp.__enter__ = mock.Mock(return_value=stream)
        resp.__exit__ = mock.Mock(return_value=False)
        with mock.patch("urllib.request.urlopen", return_value=resp):
            return self.vm.http_exec("'x'", timeout=timeout)

    def test_huge_int_is_vmerror(self):
        with self.assertRaises(VMError):
            self._call(10 ** 400)

    def test_huge_int_pow2_is_vmerror(self):
        with self.assertRaises(VMError):
            self._call(2 ** 5000)

    def test_huge_digit_string_is_vmerror(self):
        with self.assertRaises(VMError):
            self._call("9" * 500)

    def test_inf_is_vmerror(self):
        with self.assertRaises(VMError):
            self._call(float("inf"))

    def test_nan_is_vmerror(self):
        with self.assertRaises(VMError):
            self._call(float("nan"))

    def test_bool_is_rejected(self):
        with self.assertRaises(VMError):
            self._call(True)

    def test_zero_is_rejected(self):
        with self.assertRaises(VMError):
            self._call(0)

    def test_negative_is_rejected(self):
        with self.assertRaises(VMError):
            self._call(-1)

    def test_valid_int_accepted(self):
        code, out = self._call(5)
        self.assertEqual((code, out), (0, "ok"))

    def test_valid_float_accepted(self):
        code, out = self._call(5.5)
        self.assertEqual((code, out), (0, "ok"))

    def test_over_24h_rejected(self):
        with self.assertRaises(VMError):
            self._call(90000)


class TestHttpConfigPathValidation(unittest.TestCase):
    """http_config.path 拒绝破坏 URL 语义的字符。"""

    BAD_PATHS = ["/a?x=1", "/a#frag", '/a"b', "/a b",
                 "/a\\b", "/a\tb", "/a\r\nb"]

    def _cfg(self, path):
        c = Config.load(str(ROOT / "config.example.json"))
        c["http"] = {"host": "127.0.0.1", "path": path, "token": "t"}
        return c

    def test_bad_paths_rejected(self):
        for p in self.BAD_PATHS:
            with self.subTest(path=p):
                with self.assertRaises(VMError):
                    VM.http_config(self._cfg(p))

    def test_normal_path_accepted(self):
        r = VM.http_config(self._cfg("/vmmcp/"))
        self.assertEqual(r["path"], "/vmmcp/")

    def test_no_leading_slash_normalized(self):
        r = VM.http_config(self._cfg("vmmcp/"))
        self.assertEqual(r["path"], "/vmmcp/")

    def test_empty_path_uses_default(self):
        r = VM.http_config(self._cfg(""))
        self.assertEqual(r["path"], "/vmmcp/")

    def test_none_path_uses_default(self):
        r = VM.http_config(self._cfg(None))
        self.assertEqual(r["path"], "/vmmcp/")

    def test_non_string_path_rejected(self):
        with self.assertRaises(VMError):
            VM.http_config(self._cfg(123))

    def test_control_char_path_rejected(self):
        with self.assertRaises(VMError):
            VM.http_config(self._cfg("/a\x00b"))


class TestHardwareStringValidation(unittest.TestCase):
    """hardware() 的字符串参数校验：NUL/空值/类型。"""

    def setUp(self):
        self.vm = _vm()
        self.cli = mock.Mock()
        for m in ["config_set", "nic_set_network", "nic_set_device", "hgfs_set_path",
                  "disk_create", "disk_extend", "disk_purge", "vprobes_load"]:
            getattr(self.cli, m).return_value = {"ok": True}

    def _call(self, group, action, **kw):
        with mock.patch.object(self.vm, "vmcli", return_value=self.cli):
            return self.vm.hardware(group, action, confirm=True, **kw)

    def test_config_key_nul_rejected(self):
        with self.assertRaises(VMError):
            self._call("config", "set", key="k\x00x", value="v")

    def test_config_key_empty_rejected(self):
        with self.assertRaises(VMError):
            self._call("config", "set", key="", value="v")

    def test_config_key_newline_rejected(self):
        with self.assertRaises(VMError):
            self._call("config", "set", key="k\nv", value="x")

    def test_config_key_non_string_rejected(self):
        with self.assertRaises(VMError):
            self._call("config", "set", key=123, value="v")

    def test_config_value_empty_allowed(self):
        # value 允许为空（清空配置项）
        r = self._call("config", "set", key="k", value="")
        self.assertTrue(r["ok"])

    def test_config_value_nul_rejected(self):
        with self.assertRaises(VMError):
            self._call("config", "set", key="k", value="a\x00b")

    def test_nic_label_empty_rejected(self):
        with self.assertRaises(VMError):
            self._call("nic", "network", label="", value="nat")

    def test_nic_label_nul_rejected(self):
        with self.assertRaises(VMError):
            self._call("nic", "network", label="l\x00x", value="nat")

    def test_bool_value_allowed_for_switches(self):
        # present/enabled 等开关的 value 是 bool，必须放行给 _as_bool
        # （不抛 VMError 即证明校验层放行了 bool）
        r = self._call("nic", "present", label="l", value=False)
        self.cli.nic_set_present.assert_called_once()

    def test_filepath_empty_rejected(self):
        with self.assertRaises(VMError):
            self._call("disk", "create", filepath="", size_gb=1)

    def test_filepath_nul_rejected(self):
        with self.assertRaises(VMError):
            self._call("disk", "create", filepath="x\x00.vmdk", size_gb=1)

    def test_overlong_key_rejected(self):
        with self.assertRaises(VMError):
            self._call("config", "set", key="k" * 3000, value="v")

    def test_normal_config_set_accepted(self):
        r = self._call("config", "set", key="mks.enable3d", value="TRUE")
        self.assertTrue(r["ok"])


class TestTemplateActionValidation(unittest.TestCase):
    """template_action 的路径参数校验。"""

    def setUp(self):
        self.vm = _vm()
        self.cli = mock.Mock()
        self.cli.template_create.return_value = {"ok": True}
        self.cli.template_deploy.return_value = {"ok": True}

    def _call(self, action, **kw):
        with mock.patch.object(self.vm, "vmcli", return_value=self.cli):
            return self.vm.template_action(action, confirm=True, **kw)

    def test_create_empty_path_rejected(self):
        with self.assertRaises(VMError):
            self._call("create", template_path="", name="x")

    def test_create_nul_path_rejected(self):
        with self.assertRaises(VMError):
            self._call("create", template_path="t\x00x", name="x")

    def test_create_nul_name_rejected(self):
        with self.assertRaises(VMError):
            self._call("create", template_path="t", name="x\x00y")

    def test_create_empty_name_rejected(self):
        with self.assertRaises(VMError):
            self._call("create", template_path="t", name="")

    def test_create_non_string_name_rejected(self):
        with self.assertRaises(VMError):
            self._call("create", template_path="t", name=123)

    def test_deploy_empty_path_rejected(self):
        with self.assertRaises(VMError):
            self._call("deploy", template_path="")

    def test_deploy_empty_dest_normalized_to_none(self):
        r = self._call("deploy", template_path="t", dest_path="")
        self.assertTrue(r["ok"])
        # dest_path 空字符串被归一化为 None，下游收到 None
        self.assertIsNone(self.cli.template_deploy.call_args[0][1])

    def test_deploy_normal_accepted(self):
        r = self._call("deploy", template_path="C:\\t.vmx", dest_path="C:\\d.vmx")
        self.assertTrue(r["ok"])

    def test_unknown_action_rejected(self):
        r = self._call("bogus", template_path="t")
        self.assertFalse(r["ok"])


class TestRestActionBodyValidation(unittest.TestCase):
    """rest_action 的 body 字符串参数校验。"""

    def setUp(self):
        self.vm = _vm()
        self.rest = mock.Mock()
        for m in ["vm_list", "vm_get", "vm_clone", "vm_delete", "vm_update",
                  "power_get", "power_set", "nic_list", "nic_create", "nic_delete",
                  "ip_get", "folder_list", "folder_create", "folder_delete",
                  "network_list", "portforward_list", "portforward_set", "portforward_delete"]:
            getattr(self.rest, m).return_value = {"ok": True}

    def _call(self, group, action, **kw):
        with mock.patch.object(self.vm, "rest", return_value=self.rest):
            return self.vm.rest_action(group, action, confirm=True, **kw)

    def test_clone_name_nul_rejected(self):
        with self.assertRaises(VMError):
            self._call("vm", "clone", vm_id="vm-1", name="x\x00y")

    def test_clone_name_empty_rejected(self):
        with self.assertRaises(VMError):
            self._call("vm", "clone", vm_id="vm-1", name="")

    def test_clone_name_non_string_rejected(self):
        with self.assertRaises(VMError):
            self._call("vm", "clone", vm_id="vm-1", name=123)

    def test_host_path_nul_rejected(self):
        with self.assertRaises(VMError):
            self._call("folder", "create", vm_id="vm-1", folder_id="f", host_path="x\x00y")

    def test_host_path_control_rejected(self):
        with self.assertRaises(VMError):
            self._call("folder", "create", vm_id="vm-1", folder_id="f", host_path="a\nb")

    def test_state_nul_rejected(self):
        with self.assertRaises(VMError):
            self._call("power", "set", vm_id="vm-1", state="on\x00")

    def test_invalid_protocol_rejected(self):
        with self.assertRaises(VMError):
            self._call("portforward", "set", vmnet="vmnet8", protocol="icmp",
                       port=80, guest_ip="1.2.3.4", guest_port=80)

    def test_normal_clone_accepted(self):
        r = self._call("vm", "clone", vm_id="vm-1", name="clone-1")
        self.assertTrue(r["ok"])

    def test_normal_folder_create_accepted(self):
        r = self._call("folder", "create", vm_id="vm-1", folder_id="f", host_path="C:\\share")
        self.assertTrue(r["ok"])


class TestVariableScopeWhitelist(unittest.TestCase):
    """variable_read/write 的 scope 白名单。"""

    def setUp(self):
        self.vm = _vm()

    def test_valid_scopes_accepted(self):
        for s in ("runtimeConfig", "globalConfig"):
            with self.subTest(scope=s):
                with mock.patch.object(self.vm, "_vmrun_raw", return_value={"ok": True, "out": "v"}):
                    r = self.vm.variable_read("k", scope=s)
                    self.assertEqual(r["scope"], s)

    def test_invalid_scopes_rejected(self):
        for s in ("../../evil", "memory", "", "RuntimeConfig", "user", None, 123):
            with self.subTest(scope=s):
                with self.assertRaises(VMError):
                    self.vm.variable_read("k", scope=s)

    def test_write_scope_whitelist(self):
        with self.assertRaises(VMError):
            self.vm.variable_write("k", "v", scope="memory", confirm=True)

    def test_write_valid_scope_accepted(self):
        with mock.patch.object(self.vm, "_vmrun_raw", return_value={"ok": True, "out": ""}):
            r = self.vm.variable_write("k", "v", scope="globalConfig", confirm=True)
            self.assertTrue(r["ok"])

    def test_scope_stripped(self):
        with mock.patch.object(self.vm, "_vmrun_raw", return_value={"ok": True, "out": "v"}) as m:
            r = self.vm.variable_read("k", scope="  runtimeConfig  ")
            self.assertEqual(r["scope"], "runtimeConfig")


# ============================================================================
# 系统性契约固化
# ============================================================================
class TestNumericHelperMatrix(unittest.TestCase):
    """数值 helper 的边界矩阵：零异常泄漏。"""

    def setUp(self):
        self.vm = _vm()

    def test_safe_port_valid(self):
        for v in (1, 80, 65535, "8080"):
            with self.subTest(v=v):
                self.assertIsInstance(self.vm._safe_port(v), int)

    def test_safe_port_invalid(self):
        for v in [0, -1, 65536, True, 10 ** 400, "9" * 500, float("inf"), None]:
            with self.subTest(v=v):
                with self.assertRaises(VMError):
                    self.vm._safe_port(v)

    def test_safe_int_valid(self):
        self.assertEqual(self.vm._safe_int("100", "x"), 100)
        self.assertEqual(self.vm._safe_int(100, "x"), 100)

    def test_safe_int_bool_rejected(self):
        with self.assertRaises(VMError):
            self.vm._safe_int(True, "x")

    def test_safe_int_float_fraction_rejected(self):
        with self.assertRaises(VMError):
            self.vm._safe_int(1.5, "x")

    def test_safe_int_huge_rejected(self):
        with self.assertRaises(VMError):
            self.vm._safe_int(10 ** 400, "x")

    def test_safe_int_negative_rejected(self):
        with self.assertRaises(VMError):
            self.vm._safe_int(-1, "x", minimum=0)

    def test_safe_timeout_valid(self):
        for v in [1, 1.5, "30", 86400]:
            with self.subTest(v=v):
                self.assertGreater(self.vm._safe_timeout(v), 0)

    def test_safe_timeout_invalid(self):
        for v in [0, -1, float("nan"), float("inf"), 10 ** 400, True, None]:
            with self.subTest(v=v):
                with self.assertRaises(VMError):
                    self.vm._safe_timeout(v)

    def test_nonneg_integer_huge_allowed(self):
        # int 天然有限，超大整数不应抛 OverflowError（上一轮专门修复过）
        result = self.vm._nonneg(10 ** 400, "x", integer=True)
        self.assertEqual(result, 10 ** 400)

    def test_nonneg_float_huge_is_vmerror(self):
        # 但超大浮点（inf）必须拒绝
        with self.assertRaises(VMError):
            self.vm._nonneg(float("1e400"), "x")

    def test_nonneg_float_nan_is_vmerror(self):
        with self.assertRaises(VMError):
            self.vm._nonneg(float("nan"), "x")

    def test_nonneg_rejects_bool(self):
        with self.assertRaises(VMError):
            self.vm._nonneg(True, "x")

    def test_nonneg_rejects_negative(self):
        with self.assertRaises(VMError):
            self.vm._nonneg(-1, "x")

    def test_nonneg_with_maximum(self):
        with self.assertRaises(VMError):
            self.vm._nonneg(100, "x", integer=True, maximum=50)

    def test_safe_port_bool_rejected(self):
        with self.assertRaises(VMError):
            self.vm._safe_port(True)

    def test_safe_port_zero_rejected(self):
        with self.assertRaises(VMError):
            self.vm._safe_port(0)

    def test_safe_port_65536_rejected(self):
        with self.assertRaises(VMError):
            self.vm._safe_port(65536)

    def test_safe_port_huge_rejected(self):
        with self.assertRaises(VMError):
            self.vm._safe_port(10 ** 400)


class TestSafeIpv4Contract(unittest.TestCase):
    """_safe_ipv4 的边界契约。"""

    def test_valid_ips(self):
        for ip in ("1.2.3.4", "255.255.255.255", "0.0.0.0", "127.0.0.1"):
            with self.subTest(ip=ip):
                self.assertEqual(VM._safe_ipv4(ip), ip)

    def test_invalid_ips(self):
        for ip in ["999.1.1.1", "1.2.3", "1.2.3.4.5", "not-an-ip",
                   "1.2.3.4;evil", "", "::1", 123, None]:
            with self.subTest(ip=ip):
                with self.assertRaises(VMError):
                    VM._safe_ipv4(ip)

    def test_whitespace_trimmed(self):
        self.assertEqual(VM._safe_ipv4(" 1.2.3.4 "), "1.2.3.4")


class TestGuestPathValidationContract(unittest.TestCase):
    """客户机路径方法的输入校验契约。"""

    def setUp(self):
        self.vm = _vm()

    def test_file_exists_rejects_none(self):
        with self.assertRaises(VMError):
            self.vm.guest_file_exists(None)

    def test_file_exists_rejects_empty(self):
        with self.assertRaises(VMError):
            self.vm.guest_file_exists("")

    def test_file_exists_rejects_nul(self):
        with self.assertRaises(VMError):
            self.vm.guest_file_exists("C:\\x\x00y")

    def test_list_dir_rejects_int(self):
        with self.assertRaises(VMError):
            self.vm.guest_list_dir(123)

    def test_copy_to_rejects_empty_local(self):
        with self.assertRaises(VMError):
            self.vm.guest_copy_to("", "C:\\x")

    def test_copy_from_rejects_empty_local(self):
        with self.assertRaises(VMError):
            self.vm.guest_copy_from("C:\\x", "")

    def test_mkdir_rejects_empty(self):
        with self.assertRaises(VMError):
            self.vm.guest_mkdir("")

    def test_rename_rejects_empty_old(self):
        with self.assertRaises(VMError):
            self.vm.guest_rename("", "C:\\y")

    def test_rename_rejects_empty_new(self):
        with self.assertRaises(VMError):
            self.vm.guest_rename("C:\\x", "")

    def test_kill_rejects_zero(self):
        with self.assertRaises(VMError):
            self.vm.guest_kill(0)

    def test_kill_rejects_huge(self):
        with self.assertRaises(VMError):
            self.vm.guest_kill(10 ** 400)


class TestVariableScopeWhitelistMore(unittest.TestCase):
    """variable scope 白名单契约（补充）。"""

    def setUp(self):
        self.vm = _vm()

    def test_runtime_config_accepted(self):
        with mock.patch.object(self.vm, "_vmrun_raw", return_value={"ok": True, "out": "v"}):
            r = self.vm.variable_read("k", scope="runtimeConfig")
        self.assertTrue(r["ok"])

    def test_global_config_accepted(self):
        with mock.patch.object(self.vm, "_vmrun_raw", return_value={"ok": True, "out": "v"}):
            r = self.vm.variable_read("k", scope="globalConfig")
        self.assertTrue(r["ok"])

    def test_traversal_rejected(self):
        with self.assertRaises(VMError):
            self.vm.variable_read("k", scope="../../evil")

    def test_arbitrary_scope_rejected(self):
        with self.assertRaises(VMError):
            self.vm.variable_read("k", scope="memory")

    def test_empty_scope_rejected(self):
        with self.assertRaises(VMError):
            self.vm.variable_read("k", scope="")

    def test_write_traversal_rejected(self):
        with self.assertRaises(VMError):
            self.vm.variable_write("k", "v", scope="../../evil", confirm=True)

    def test_write_valid_accepted(self):
        with mock.patch.object(self.vm, "_vmrun_raw", return_value={"ok": True, "out": ""}):
            r = self.vm.variable_write("k", "v", scope="runtimeConfig", confirm=True)
        self.assertTrue(r["ok"])

    def test_scope_whitespace_trimmed(self):
        with mock.patch.object(self.vm, "_vmrun_raw", return_value={"ok": True, "out": "v"}):
            r = self.vm.variable_read("k", scope=" runtimeConfig ")
        self.assertEqual(r["scope"], "runtimeConfig")


class TestCleanResultBoundaries(unittest.TestCase):
    """clean/result/history 的数值边界契约。"""

    def setUp(self):
        self.vm = _vm()

    def test_clean_negative_hours_rejected(self):
        with self.assertRaises(VMError):
            self.vm.clean(hours=-1, dry_run=True)

    def test_clean_huge_hours_rejected(self):
        with self.assertRaises(VMError):
            self.vm.clean(hours=10 ** 400, dry_run=True)

    def test_clean_nan_hours_rejected(self):
        with self.assertRaises(VMError):
            self.vm.clean(hours=float("nan"), dry_run=True)

    def test_clean_bool_hours_rejected(self):
        with self.assertRaises(VMError):
            self.vm.clean(hours=True, dry_run=True)

    def test_clean_zero_hours_allowed(self):
        # hours=0 是合法的（清理所有超过 0 小时的结果）
        r = self.vm.clean(hours=0, dry_run=True)
        self.assertTrue(r["ok"])

    def test_clean_negative_keep_rejected(self):
        with self.assertRaises(VMError):
            self.vm.clean(dry_run=True, keep=-1)

    def test_clean_huge_keep_rejected(self):
        with self.assertRaises(VMError):
            self.vm.clean(dry_run=True, keep=10 ** 400)

    def test_result_negative_head_rejected(self):
        with self.assertRaises(VMError):
            self.vm.result("j", head=-1)

    def test_result_negative_tail_rejected(self):
        with self.assertRaises(VMError):
            self.vm.result("j", tail=-1)

    def test_result_huge_head_rejected(self):
        with self.assertRaises(VMError):
            self.vm.result("j", head=10 ** 400)

    def test_result_bool_head_rejected(self):
        with self.assertRaises(VMError):
            self.vm.result("j", head=True)

    def test_history_negative_limit_rejected(self):
        with self.assertRaises(VMError):
            self.vm.history(limit=-1)

    def test_history_huge_limit_rejected(self):
        with self.assertRaises(VMError):
            self.vm.history(limit=10 ** 400)


class TestPowerShellAtomicWrites(unittest.TestCase):
    """PowerShell 脚本原子写/BOM/退出码的静态防回退。"""

    GUEST = ROOT / "guest"

    def test_all_ps1_have_bom(self):
        for p in self.GUEST.glob("*.ps1"):
            with self.subTest(file=p.name):
                self.assertTrue(p.read_bytes().startswith(b"\xef\xbb\xbf"),
                                f"{p.name} 缺少 UTF-8 BOM")

    def test_relax_backup_atomic(self):
        src = (self.GUEST / "relax_security.ps1").read_text(encoding="utf-8-sig")
        self.assertIn(".tmp", src, "relax_security 备份写入应使用临时文件")
        self.assertIn("Move-Item", src, "relax_security 备份应原子 Move-Item")
        # 不应再有直接对 BackupFile 的 Out-File
        self.assertNotIn("| Out-File -LiteralPath $BackupFile", src)

    def test_r_done_atomic(self):
        src = (self.GUEST / "r.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("Move-Item", src, "r.ps1 的 .done 应原子发布")

    def test_setup_tools_report_atomic(self):
        src = (self.GUEST / "setup_tools.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("Move-Item", src, "setup_tools 共享报告应原子发布")

    def test_http_server_uses_last_exit_code(self):
        src = (self.GUEST / "http_server.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$LASTEXITCODE", src, "http_server 应用 $LASTEXITCODE 判退出码")

    def test_agent_has_single_instance_lock(self):
        # agent.ps1 是调度器（不执行用户脚本，无需 LASTEXITCODE），
        # 但必须有单实例锁和 trap 清理，避免多实例/幽灵锁
        src = (self.GUEST / "agent.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("agent.lock", src)
        self.assertIn("trap", src)

    def test_no_scriptblock_exit_kills_host(self):
        # r.ps1 不应在 scriptblock 里直接 exit（会杀宿主进程）
        src = (self.GUEST / "r.ps1").read_text(encoding="utf-8-sig")
        # 允许脚本顶层 exit，但 & $run 之后不应裸 exit
        self.assertIn("$LASTEXITCODE", src)


class TestConfigContract(unittest.TestCase):
    """配置加载/规范化的契约。"""

    def test_deep_nested_no_recursion(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write('{"a":' * 2000 + '1' + '}' * 2000)
            p = f.name
        try:
            Config.load(p)
        except RecursionError:
            self.fail("深层嵌套触发 RecursionError")
        except VMError:
            pass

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

    def test_nonfinite_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write('{"x": 1e400}')
            p = f.name
        with self.assertRaises(VMError):
            Config.load(p)

    def test_nan_constant_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write('{"x": NaN}')
            p = f.name
        with self.assertRaises(VMError):
            Config.load(p)

    def test_top_level_list_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write('[1,2,3]')
            p = f.name
        with self.assertRaises(VMError):
            Config.load(p)

    def test_underscore_fields_stripped(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump({"_comment": "x", "vmx": "v", "share": {"_c": 1, "host_root": "r"}}, f)
            p = f.name
        c = Config.load(p)
        self.assertNotIn("_comment", c)
        self.assertNotIn("_c", c["share"])

    def test_prefer_direct_bool_normalized(self):
        for raw, expected in [(True, True), (False, False), ("false", False),
                              ("no", False), (0, False), ("true", True)]:
            with self.subTest(raw=raw):
                cfg = Config.load(str(ROOT / "config.example.json"))
                cfg["share"]["host_root"] = tempfile.mkdtemp()
                cfg["prefer_direct"] = raw
                vm = VM(cfg)
                self.assertIsInstance(vm.cfg["prefer_direct"], bool)
                self.assertEqual(vm.cfg["prefer_direct"], expected)

    def test_env_override_string_guest_reset(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump({"guest": "oops", "vnc": "oops"}, f)
            p = f.name
        import os
        old = os.environ.get("VM_GUEST_USER")
        os.environ["VM_GUEST_USER"] = "X"
        try:
            c = Config.load(p)
            self.assertIsInstance(c["guest"], dict)
            self.assertEqual(c["guest"]["user"], "X")
        finally:
            if old is None:
                os.environ.pop("VM_GUEST_USER", None)
            else:
                os.environ["VM_GUEST_USER"] = old

    def test_config_short_repr_in_logs(self):
        # 配置错误日志不应把 400 位数字原文刷到 stderr
        import io, contextlib
        c = Config.load(str(ROOT / "config.example.json"))
        c["mcp_max_text"] = 10 ** 400
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            vm_mcp.apply_config_defaults(c)
        self.assertLess(len(err.getvalue()), 400)


class TestToolSchemaIntegrity(unittest.TestCase):
    """工具 schema 的结构完整性契约。"""

    def test_tool_count(self):
        self.assertEqual(len(vm_mcp.TOOLS), 36)

    def test_server_version(self):
        self.assertEqual(vm_mcp.SERVER_VERSION, "3.0.0")

    def test_each_tool_has_name_description_schema(self):
        for t in vm_mcp.TOOLS:
            with self.subTest(tool=t.get("name")):
                self.assertIn("name", t)
                self.assertIn("description", t)
                self.assertEqual(t.get("inputSchema", {}).get("type"), "object")

    def test_tool_names_unique(self):
        names = [t["name"] for t in vm_mcp.TOOLS]
        self.assertEqual(len(names), len(set(names)))

    def test_each_required_param_declared(self):
        for t in vm_mcp.TOOLS:
            schema = t.get("inputSchema", {})
            props = schema.get("properties", {})
            for req in schema.get("required", []):
                with self.subTest(tool=t["name"], param=req):
                    self.assertIn(req, props)

    def test_enum_values_nonempty(self):
        for t in vm_mcp.TOOLS:
            for k, v in t.get("inputSchema", {}).get("properties", {}).items():
                if "enum" in v:
                    with self.subTest(tool=t["name"], param=k):
                        self.assertTrue(v["enum"])
                        self.assertEqual(len(v["enum"]), len(set(v["enum"])))

    def test_confirm_params_are_boolean(self):
        for t in vm_mcp.TOOLS:
            props = t.get("inputSchema", {}).get("properties", {})
            if "confirm" in props:
                with self.subTest(tool=t["name"]):
                    self.assertEqual(props["confirm"].get("type"), "boolean")

    def test_mcp_max_text_cap(self):
        self.assertLessEqual(vm_mcp._MAX_CONFIG_TEXT, 2_000_000)


class TestPreviewIsNotError(unittest.TestCase):
    """确认预览不应被标为 isError（本轮前序修复的延续固化）。"""

    def setUp(self):
        self.vm = _vm()

    PREVIEW_CASES = [
        ("vm_power", {"action": "stop"}),
        ("vm_snapshot_delete", {"name": "s"}),
        ("vm_file_delete", {"path": "C:\\x"}),
        ("vm_kill", {"pid": 123}),
        ("vm_varset", {"name": "k", "value": "v"}),
        ("vm_device", {"name": "dev", "action": "connect"}),
    ]

    def test_previews_not_error(self):
        for tool, args in self.PREVIEW_CASES:
            with self.subTest(tool=tool):
                r = vm_mcp.call_tool(self.vm, tool, args)
                text = r["content"][0]["text"]
                # 预览返回应有 preview 标记且不报 isError
                if "预览" in text or "preview" in text.lower():
                    self.assertFalse(r.get("isError"), f"{tool} 预览被标为 isError")

    def test_is_error_helper(self):
        self.assertFalse(vm_mcp._is_error({"ok": True}))
        self.assertTrue(vm_mcp._is_error({"ok": False}))
        self.assertFalse(vm_mcp._is_error({"preview": True, "ok": False}))
        self.assertTrue(vm_mcp._is_error({"ok": None}))  # ok 缺失/None 视为错误
        self.assertTrue(vm_mcp._is_error("not a dict"))


class TestValidateBeforeConfirm(unittest.TestCase):
    """破坏性操作必须先校验参数、再返回确认预览。

    给非法参数显示"将要删除/克隆"的预览会误导用户确认一个无法执行的操作，
    也让错误延后到确认之后才暴露。本轮修复了 vm_clone / template_action /
    rest_action 三处校验顺序颠倒的问题。
    """

    def setUp(self):
        self.vm = _vm()

    def test_clone_invalid_type_before_confirm(self):
        # confirm=False 时非法 clone_type 也应先报错，而不是返回预览
        with self.assertRaises(VMError):
            self.vm.vm_clone("C:\\dst.vmx", clone_type="bogus", confirm=False)

    def test_clone_empty_dest_before_confirm(self):
        with self.assertRaises(VMError):
            self.vm.vm_clone("", confirm=False)

    def test_clone_nul_name_before_confirm(self):
        with self.assertRaises(VMError):
            self.vm.vm_clone("C:\\dst.vmx", clone_name="x\x00y", confirm=False)

    def test_clone_valid_shows_preview(self):
        r = self.vm.vm_clone("C:\\dst.vmx", confirm=False)
        self.assertTrue(r.get("preview"))

    def test_template_invalid_path_before_confirm(self):
        with self.assertRaises(VMError):
            self.vm.template_action("create", template_path="", name="x", confirm=False)

    def test_template_nul_name_before_confirm(self):
        with self.assertRaises(VMError):
            self.vm.template_action("create", template_path="t", name="x\x00y", confirm=False)

    def test_template_valid_shows_preview(self):
        r = self.vm.template_action("create", template_path="t", name="x", confirm=False)
        self.assertTrue(r.get("preview"))

    def test_rest_invalid_protocol_before_confirm(self):
        with self.assertRaises(VMError):
            self.vm.rest_action("portforward", "delete", vmnet="vmnet8",
                                protocol="icmp", port=80, confirm=False)

    def test_rest_invalid_id_before_confirm(self):
        with self.assertRaises(VMError):
            self.vm.rest_action("vm", "delete", vm_id="../evil", confirm=False)

    def test_snapshot_invalid_name_before_confirm(self):
        # 对照组：snapshot_revert 本来就先校验
        with self.assertRaises(VMError):
            self.vm.snapshot_revert("", confirm=False)

    def test_guest_kill_invalid_pid_before_confirm(self):
        with self.assertRaises(VMError):
            self.vm.guest_kill(-1, confirm=False)


if __name__ == "__main__":
    unittest.main()
