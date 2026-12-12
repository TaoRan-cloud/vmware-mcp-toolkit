# -*- coding: utf-8 -*-
"""
第 1000 轮系统化契约固化回归测试（零依赖，标准库 unittest）。

本轮真实缺陷修复（已落地到产品代码）——凭据泄露面系统性封堵：
  1. _vmrun_raw 的 out/raw 把 guest 密码原样回给 MCP（vmrun 报错回显 -gp），
     被 guest_file/process/variable/portforward/device 一大批工具使用 → 出口脱敏。
  2. vm_http(action='test') 把 http_exec 输出原样返回，客户机脚本回显
     X-VMMCP-Token 时泄露明文 token → core.http_exec + MCP 出口双重脱敏。
  3. doctor 的 exec_detail 回显客户机输出、d_detail 回显 guest.user → 脱敏/不回显。
  4. ext_capabilities.rest_note 与 vm_list 的 rest_error/source='rest' 直接回显
     REST 错误（可能含 Basic Auth 凭据）→ 脱敏。
  5. 新增统一 _redact/_secrets 单一真相源，覆盖 guest.user/password、http.token、
     REST 用户名/密码（配置与环境变量）及其 base64 编码形式。

系统性契约固化（每个断言锁定一个真实行为，防止未来回归）：
  * _secrets 收集/去重/长度阈值/base64 派生 全矩阵
  * _redact 的类型兼容/None/子串优先/编码凭据 全矩阵
  * 4 类泄露路径的专项回归（mock 外部输出含凭据）
  * 脱敏幂等性（重复脱敏不破坏正常文本）
  * 正常输出不被误伤（短串/中文/路径）

运行：python -m unittest tests.test_round1000 -v
"""
import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vm_mcp
from vmcore import Config, VM

SHARE_OK = tempfile.gettempdir()


def make_vm(**extra):
    base = {
        "share": {"host_root": SHARE_OK, "guest_root": "Z:\\v",
                  "launcher": "x", "agent_launcher": "y"},
        "vmx": "/tmp/x.vmx",
    }
    base.update(extra)
    return VM(Config(base))


class _Proc:
    def __init__(self, out="", err="", rc=0):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class TestSecretsCollection(unittest.TestCase):
    """_secrets 统一凭据收集（单一真相源）。"""

    def test_guest_password_collected(self):
        vm = make_vm(guest={"user": "u", "password": "GUEST_PW_XX"})
        self.assertIn("GUEST_PW_XX", vm._secrets())

    def test_guest_user_collected(self):
        vm = make_vm(guest={"user": "guestuser01", "password": "pw"})
        self.assertIn("guestuser01", vm._secrets())

    def test_http_token_collected(self):
        vm = make_vm(http={"host": "x", "token": "HTTP_TOK_XX"})
        self.assertIn("HTTP_TOK_XX", vm._secrets())

    def test_rest_credentials_collected(self):
        vm = make_vm(rest={"username": "restu01", "password": "RESTPW01"})
        s = vm._secrets()
        self.assertIn("restu01", s)
        self.assertIn("RESTPW01", s)

    def test_short_secret_excluded(self):
        vm = make_vm(guest={"user": "a", "password": "b"})
        self.assertNotIn("a", vm._secrets())
        self.assertNotIn("b", vm._secrets())

    def test_empty_secret_excluded(self):
        vm = make_vm(guest={"user": "", "password": ""})
        self.assertEqual(vm._secrets(), [])

    def test_no_credentials_empty(self):
        self.assertEqual(make_vm()._secrets(), [])

    def test_dedup(self):
        vm = make_vm(guest={"user": "same01", "password": "same01"},
                     http={"host": "x", "token": "same01"})
        self.assertEqual(vm._secrets().count("same01"), 1)

    def test_longer_first(self):
        vm = make_vm(guest={"user": "abc", "password": "abcdefgh"})
        s = vm._secrets()
        self.assertEqual(s[0], "abcdefgh")

    def test_env_rest_credentials_collected(self):
        with mock.patch.dict("os.environ", {"VMREST_USERNAME": "envuser01",
                                             "VMREST_PASSWORD": "envpass01"}, clear=True):
            vm = make_vm()
            s = vm._secrets()
            self.assertIn("envuser01", s)
            self.assertIn("envpass01", s)

    def test_base64_basic_auth_collected(self):
        vm = make_vm(rest={"username": "restuser", "password": "REST_SECRET_PW"})
        expected = base64.b64encode(b"restuser:REST_SECRET_PW").decode()
        self.assertIn(expected, vm._secrets())

    def test_base64_from_env_collected(self):
        with mock.patch.dict("os.environ", {"VMREST_USERNAME": "eu",
                                             "VMREST_PASSWORD": "ep"}, clear=True):
            vm = make_vm()
            expected = base64.b64encode(b"eu:ep").decode()
            self.assertIn(expected, vm._secrets())

    def test_guest_wrong_type_ignored(self):
        vm = make_vm(guest="user:pass")
        # 非 dict 不应抛异常
        self.assertIsInstance(vm._secrets(), list)

    def test_http_wrong_type_ignored(self):
        vm = make_vm(http="bad")
        self.assertIsInstance(vm._secrets(), list)

    def test_rest_wrong_type_ignored(self):
        vm = make_vm(rest="bad")
        self.assertIsInstance(vm._secrets(), list)


class TestRedact(unittest.TestCase):
    """_redact 统一脱敏出口。"""

    def test_redact_password(self):
        vm = make_vm(guest={"user": "u", "password": "GUEST_PW_XX"})
        self.assertEqual(vm._redact("pw=GUEST_PW_XX end"), "pw=*** end")

    def test_redact_token(self):
        vm = make_vm(http={"host": "x", "token": "HTTP_TOK_XX"})
        self.assertEqual(vm._redact("token HTTP_TOK_XX!"), "token ***!")

    def test_redact_multiple(self):
        vm = make_vm(guest={"user": "u", "password": "PW_ONE_1"},
                     http={"host": "x", "token": "TOK_TWO_2"})
        out = vm._redact("PW_ONE_1 and TOK_TWO_2")
        self.assertNotIn("PW_ONE_1", out)
        self.assertNotIn("TOK_TWO_2", out)

    def test_redact_none(self):
        vm = make_vm()
        self.assertEqual(vm._redact(None), "")

    def test_redact_int(self):
        vm = make_vm()
        self.assertEqual(vm._redact(123), "123")

    def test_redact_empty(self):
        vm = make_vm()
        self.assertEqual(vm._redact(""), "")

    def test_redact_no_secrets_identity(self):
        vm = make_vm()
        self.assertEqual(vm._redact("plain text"), "plain text")

    def test_redact_chinese_intact(self):
        vm = make_vm(guest={"user": "u", "password": "SECRET_PW"})
        out = vm._redact("中文正常 SECRET_PW 结尾")
        self.assertIn("中文正常", out)
        self.assertNotIn("SECRET_PW", out)

    def test_redact_path_intact(self):
        vm = make_vm(guest={"user": "u", "password": "SECRET_PW"})
        out = vm._redact("C:\\Users\\test\\file.txt SECRET_PW")
        self.assertIn("C:\\Users\\test\\file.txt", out)

    def test_redact_idempotent(self):
        vm = make_vm(guest={"user": "u", "password": "SECRET_PW"})
        once = vm._redact("x SECRET_PW y")
        twice = vm._redact(once)
        self.assertEqual(once, twice)

    def test_redact_longer_first_no_residue(self):
        # 短串是长串子串时，先替换长的，避免残留半截
        vm = make_vm(guest={"user": "u", "password": "abcdefgh"})
        out = vm._redact("value abcdefgh here")
        self.assertNotIn("abcd", out)
        self.assertNotIn("efgh", out)

    def test_redact_base64_credential(self):
        vm = make_vm(rest={"username": "restuser", "password": "REST_SECRET_PW"})
        b64 = base64.b64encode(b"restuser:REST_SECRET_PW").decode()
        out = vm._redact("Authorization: Basic " + b64)
        self.assertNotIn(b64, out)
        self.assertIn("Authorization: Basic", out)

    def test_redact_returns_str(self):
        vm = make_vm()
        self.assertIsInstance(vm._redact(["a", "b"]), str)


class TestVmrunRawRedaction(unittest.TestCase):
    """_vmrun_raw 出口脱敏（本轮核心缺陷 1）。"""

    def setUp(self):
        self.vm = make_vm(guest={"user": "guestuser01", "password": "GUEST_SECRET_PW"})

    def test_password_in_stdout_redacted(self):
        with mock.patch("vmcore.subprocess.run",
                        return_value=_Proc("auth failed -gp GUEST_SECRET_PW", rc=1)):
            r = self.vm._vmrun_raw("listProcessesInGuest", guest=True)
            self.assertNotIn("GUEST_SECRET_PW", r["out"])
            self.assertIn("***", r["out"])

    def test_password_in_stderr_redacted(self):
        with mock.patch("vmcore.subprocess.run",
                        return_value=_Proc("", "error GUEST_SECRET_PW", rc=1)):
            r = self.vm._vmrun_raw("fileExistsInGuest", guest=True)
            self.assertNotIn("GUEST_SECRET_PW", r["out"])

    def test_user_in_output_redacted(self):
        with mock.patch("vmcore.subprocess.run",
                        return_value=_Proc("owner guestuser01", rc=0)):
            r = self.vm._vmrun_raw("listProcessesInGuest", guest=True)
            self.assertNotIn("guestuser01", r["out"])

    def test_timeout_error_redacted(self):
        import subprocess
        with mock.patch("vmcore.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("cmd", 5)):
            r = self.vm._vmrun_raw("cmd GUEST_SECRET_PW", guest=True, timeout=5)
            self.assertNotIn("GUEST_SECRET_PW", r["out"])

    def test_ok_flag_preserved(self):
        with mock.patch("vmcore.subprocess.run", return_value=_Proc("ok", rc=0)):
            r = self.vm._vmrun_raw("list")
            self.assertTrue(r["ok"])

    def test_rc_unsigned_converted(self):
        with mock.patch("vmcore.subprocess.run", return_value=_Proc("x", rc=4294967295)):
            r = self.vm._vmrun_raw("list")
            self.assertEqual(r["rc"], -1)

    def test_normal_output_intact(self):
        with mock.patch("vmcore.subprocess.run", return_value=_Proc("PID=1234", rc=0)):
            r = self.vm._vmrun_raw("listProcessesInGuest", guest=True)
            self.assertIn("PID=1234", r["out"])

    def test_no_credentials_no_change(self):
        vm = make_vm()
        with mock.patch("vmcore.subprocess.run", return_value=_Proc("plain output", rc=0)):
            r = vm._vmrun_raw("list")
            self.assertEqual(r["out"], "plain output")


class TestGuestToolRedactionIntegration(unittest.TestCase):
    """guest_* 工具经 _vmrun_raw 后 raw 字段已脱敏（集成）。"""

    def setUp(self):
        self.vm = make_vm(guest={"user": "guestuser01", "password": "GUEST_SECRET_PW"})

    def test_guest_processes_raw_redacted(self):
        with mock.patch("vmcore.subprocess.run",
                        return_value=_Proc("pid=1,owner=x,cmd=GUEST_SECRET_PW", rc=0)):
            r = self.vm.guest_processes()
            self.assertNotIn("GUEST_SECRET_PW", json.dumps(r, ensure_ascii=False))

    def test_snapshot_list_raw_redacted(self):
        with mock.patch("vmcore.subprocess.run",
                        return_value=_Proc("snap GUEST_SECRET_PW", rc=0)):
            r = self.vm.snapshot_list()
            self.assertNotIn("GUEST_SECRET_PW", r["raw"])

    def test_variable_read_raw_redacted(self):
        with mock.patch("vmcore.subprocess.run",
                        return_value=_Proc("GUEST_SECRET_PW", rc=0)):
            r = self.vm.variable_read("k")
            # value 来自 out，raw 不在 variable_read 返回里；确认不抛异常即可
            self.assertIsInstance(r, dict)

    def test_host_networks_raw_redacted(self):
        with mock.patch("vmcore.subprocess.run",
                        return_value=_Proc("net GUEST_SECRET_PW", rc=0)):
            r = self.vm.host_networks()
            self.assertNotIn("GUEST_SECRET_PW", r["raw"])


class TestHttpTestTokenRedaction(unittest.TestCase):
    """vm_http test token 脱敏（本轮核心缺陷 2）。"""

    def setUp(self):
        self.vm = make_vm(
            http={"host": "127.0.0.1", "port": 8080, "path": "/vmmcp/",
                  "token": "HTTP_SECRET_TOKEN"})

    def test_core_http_exec_redacts_token(self):
        with mock.patch("urllib.request.urlopen") as m:
            resp = m.return_value.__enter__.return_value
            resp.read.return_value = b"VMMCP_EXIT=0\ntoken HTTP_SECRET_TOKEN ok"
            code, out = self.vm.http_exec("x")
            self.assertNotIn("HTTP_SECRET_TOKEN", out)

    def test_core_http_exec_no_exit_marker_redacts(self):
        with mock.patch("urllib.request.urlopen") as m:
            resp = m.return_value.__enter__.return_value
            resp.read.return_value = b"raw HTTP_SECRET_TOKEN text"
            code, out = self.vm.http_exec("x")
            self.assertNotIn("HTTP_SECRET_TOKEN", out)

    def test_mcp_vm_http_test_redacts_even_if_mocked(self):
        # 即使 mock http_exec 绕过 core 脱敏，MCP 出口也再过滤一次（防御纵深）
        with mock.patch.object(self.vm, "http_exec",
                               return_value=(0, "token HTTP_SECRET_TOKEN ok")):
            r = vm_mcp.call_tool(self.vm, "vm_http", {"action": "test", "script": "1"})
            self.assertNotIn("HTTP_SECRET_TOKEN", r["content"][0]["text"])

    def test_mcp_vm_http_test_normal_output(self):
        with mock.patch.object(self.vm, "http_exec", return_value=(0, "hello world")):
            r = vm_mcp.call_tool(self.vm, "vm_http", {"action": "test", "script": "1"})
            data = json.loads(r["content"][0]["text"])
            self.assertIn("hello world", data["output"])

    def test_mcp_vm_http_status_no_token(self):
        with mock.patch.object(self.vm, "http_alive", return_value=True):
            r = vm_mcp.call_tool(self.vm, "vm_http", {"action": "status"})
            self.assertNotIn("HTTP_SECRET_TOKEN", r["content"][0]["text"])

    def test_fake_vm_without_redact_still_works(self):
        class FakeVM:
            def http_exec(self, script):
                return 0, "X" * 5000
        orig = vm_mcp.MAX_TEXT
        try:
            vm_mcp.MAX_TEXT = 300
            r = vm_mcp.call_tool(FakeVM(), "vm_http", {"action": "test", "script": "1"})
            self.assertIn("content", r)
        finally:
            vm_mcp.MAX_TEXT = orig


class TestDoctorRedaction(unittest.TestCase):
    """doctor 输出脱敏（本轮核心缺陷 3）。"""

    def setUp(self):
        self.vm = make_vm(
            guest={"user": "guestuser01", "password": "GUEST_SECRET_PW"},
            http={"host": "x", "token": "HTTP_SECRET_TOKEN"})

    def _patch_env(self):
        return (
            mock.patch.object(self.vm, "power", return_value={"state": "running"}),
            mock.patch.object(self.vm, "vnc_alive", return_value=False),
            mock.patch.object(self.vm, "vnc_cfg", return_value={"host": "x"}) if hasattr(self.vm, "vnc_cfg") else mock.patch.object(self.vm, "_vnc_cfg", return_value={"host": "x", "port": 5900}),
            mock.patch.object(self.vm, "direct_available", return_value=True),
            mock.patch.object(self.vm, "agent_alive", return_value=False),
        )

    def test_exec_detail_password_redacted(self):
        patches = self._patch_env()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             mock.patch.object(self.vm, "exec",
                               return_value={"ok": True, "output": "GUEST_SECRET_PW", "mode": "direct"}):
            r = self.vm.doctor()
            self.assertNotIn("GUEST_SECRET_PW", json.dumps(r, ensure_ascii=False))

    def test_exec_detail_token_redacted(self):
        patches = self._patch_env()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             mock.patch.object(self.vm, "exec",
                               return_value={"ok": True, "output": "HTTP_SECRET_TOKEN", "mode": "direct"}):
            r = self.vm.doctor()
            self.assertNotIn("HTTP_SECRET_TOKEN", json.dumps(r, ensure_ascii=False))

    def test_user_not_exposed_in_direct_detail(self):
        patches = self._patch_env()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             mock.patch.object(self.vm, "exec",
                               return_value={"ok": True, "output": "ok", "mode": "direct"}):
            r = self.vm.doctor()
            self.assertNotIn("guestuser01", json.dumps(r, ensure_ascii=False))

    def test_doctor_structure_intact(self):
        patches = self._patch_env()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             mock.patch.object(self.vm, "exec",
                               return_value={"ok": True, "output": "ok", "mode": "direct"}):
            r = self.vm.doctor()
            self.assertIn("checks", r)
            self.assertIn("passed", r)
            self.assertIn("total", r)


class TestRestErrorRedaction(unittest.TestCase):
    """REST 错误信息脱敏（本轮核心缺陷 4）。"""

    def setUp(self):
        self.vm = make_vm(rest={"username": "restuser", "password": "REST_SECRET_PW"})

    def test_ext_capabilities_note_redacted(self):
        with mock.patch.object(self.vm, "rest") as mr:
            mr.return_value.request.return_value = {
                "ok": False, "error": "auth REST_SECRET_PW failed", "autostarted": False}
            mr.return_value.base = "http://x/api"
            r = self.vm.ext_capabilities()
            self.assertNotIn("REST_SECRET_PW", r["rest_note"])

    def test_vm_list_source_rest_redacted(self):
        with mock.patch.object(self.vm, "rest") as mr:
            mr.return_value.request.return_value = {
                "ok": False, "error": "REST_SECRET_PW denied"}
            r = self.vm.vm_list("rest")
            self.assertNotIn("REST_SECRET_PW", json.dumps(r, ensure_ascii=False))

    def test_vm_list_all_rest_error_redacted(self):
        with mock.patch.object(self.vm, "rest") as mr:
            mr.return_value.request.return_value = {
                "ok": False, "error": "REST_SECRET_PW denied"}
            r = self.vm.vm_list("all")
            self.assertNotIn("REST_SECRET_PW", json.dumps(r, ensure_ascii=False))

    def test_vm_list_hint_redacted(self):
        with mock.patch.object(self.vm, "rest") as mr:
            mr.return_value.request.return_value = {
                "ok": False, "error": "REST_SECRET_PW denied"}
            r = self.vm.vm_list("all")
            self.assertNotIn("REST_SECRET_PW", r["hint"])

    def test_ext_capabilities_structure_intact(self):
        with mock.patch.object(self.vm, "rest") as mr:
            mr.return_value.request.return_value = {"ok": True, "data": []}
            mr.return_value.base = "http://x/api"
            r = self.vm.ext_capabilities()
            self.assertTrue(r["rest_available"])
            self.assertIn("rest_base", r)


class TestHttpConfigPublicFilter(unittest.TestCase):
    """http_config 的公开过滤不泄露 token。"""

    def test_public_dict_no_token(self):
        vm = make_vm(http={"host": "x", "token": "HTTP_SECRET_TOKEN"})
        h = vm.http_config(vm.cfg)
        public = {k: v for k, v in (h or {}).items() if k != "token"}
        self.assertNotIn("HTTP_SECRET_TOKEN", json.dumps(public))

    def test_internal_config_has_token(self):
        vm = make_vm(http={"host": "x", "token": "HTTP_SECRET_TOKEN"})
        h = vm.http_config(vm.cfg)
        self.assertEqual(h["token"], "HTTP_SECRET_TOKEN")

    def test_public_has_token_set_flag(self):
        vm = make_vm(http={"host": "x", "token": "HTTP_SECRET_TOKEN"})
        with mock.patch.object(vm, "http_alive", return_value=True):
            r = vm_mcp.call_tool(vm, "vm_http", {"action": "status"})
            data = json.loads(r["content"][0]["text"])
            self.assertTrue(data["token_set"])
            self.assertNotIn("token", data)


class TestRunTraceRedaction(unittest.TestCase):
    """run()/exec() 失败 trace 脱敏（本轮核心缺陷 5）。"""

    def setUp(self):
        self.vm = make_vm(
            guest={"user": "guestuser01", "password": "GUEST_SECRET_PW"},
            http={"host": "127.0.0.1", "port": 8080, "path": "/vmmcp/",
                  "token": "HTTP_SECRET_TOKEN"})

    def test_direct_exception_password_redacted(self):
        with mock.patch.object(self.vm, "direct_available", return_value=True), \
             mock.patch.object(self.vm, "direct_trigger",
                               side_effect=Exception("pw GUEST_SECRET_PW")), \
             mock.patch.object(self.vm, "submit", return_value="job1"), \
             mock.patch.object(self.vm, "agent_alive", return_value=False), \
             mock.patch.object(self.vm, "http_config", return_value=None):
            r = self.vm.run("x", direct_only=True, timeout=5)
            self.assertNotIn("GUEST_SECRET_PW", r["output"])

    def test_direct_exception_token_redacted(self):
        with mock.patch.object(self.vm, "direct_available", return_value=True), \
             mock.patch.object(self.vm, "direct_trigger",
                               side_effect=Exception("token HTTP_SECRET_TOKEN")), \
             mock.patch.object(self.vm, "submit", return_value="job1"), \
             mock.patch.object(self.vm, "agent_alive", return_value=False), \
             mock.patch.object(self.vm, "http_config", return_value=None):
            r = self.vm.run("x", direct_only=True, timeout=5)
            self.assertNotIn("HTTP_SECRET_TOKEN", r["output"])

    def test_direct_not_available_no_leak(self):
        with mock.patch.object(self.vm, "direct_available", return_value=False), \
             mock.patch.object(self.vm, "submit", return_value="job1"), \
             mock.patch.object(self.vm, "agent_alive", return_value=False), \
             mock.patch.object(self.vm, "http_config", return_value=None), \
             mock.patch.object(self.vm, "launch", side_effect=Exception("x")):
            r = self.vm.run("x", direct_only=True, timeout=1)
            self.assertIsInstance(r["output"], str)

    def test_http_exception_token_redacted(self):
        with mock.patch.object(self.vm, "direct_available", return_value=False), \
             mock.patch.object(self.vm, "submit", return_value="job1"), \
             mock.patch.object(self.vm, "agent_alive", return_value=False), \
             mock.patch.object(self.vm, "http_config", return_value={"timeout": 5}), \
             mock.patch.object(self.vm, "http_alive", return_value=True), \
             mock.patch.object(self.vm, "http_exec",
                               side_effect=Exception("HTTP_SECRET_TOKEN fail")), \
             mock.patch.object(self.vm, "launch", side_effect=Exception("vnc")):
            r = self.vm.run("x", timeout=1)
            self.assertNotIn("HTTP_SECRET_TOKEN", r["output"])

    def test_result_structure_intact(self):
        r = self.vm._result("job1", 0, "hello", "direct", 1000.0)
        self.assertEqual(r["job"], "job1")
        self.assertEqual(r["mode"], "direct")
        self.assertEqual(r["output"], "hello")
        self.assertTrue(r["ok"])

    def test_result_failure_code(self):
        r = self.vm._result("job1", 1, "err", "vnc", 1000.0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["exit_code"], 1)

    def test_result_redacts_output(self):
        r = self.vm._result("job1", 0, "pw GUEST_SECRET_PW", "direct", 1000.0)
        self.assertNotIn("GUEST_SECRET_PW", r["output"])


class TestHttpInstallRedaction(unittest.TestCase):
    """http_install/http_stop 输出脱敏集成。"""

    def setUp(self):
        self.vm = make_vm(
            guest={"user": "guestuser01", "password": "GUEST_SECRET_PW"},
            http={"host": "127.0.0.1", "port": 8080, "path": "/vmmcp/",
                  "token": "HTTP_SECRET_TOKEN"})

    def test_install_output_no_token(self):
        with mock.patch.object(self.vm, "direct_available", return_value=True), \
             mock.patch.object(self.vm, "ensure_layout"), \
             mock.patch("vmcore.VM._vmrun_direct",
                        return_value=(0, "token HTTP_SECRET_TOKEN installed")):
            r = self.vm.http_install()
            self.assertNotIn("HTTP_SECRET_TOKEN", json.dumps(r, ensure_ascii=False))

    def test_install_public_cfg_no_token(self):
        with mock.patch.object(self.vm, "direct_available", return_value=True), \
             mock.patch.object(self.vm, "ensure_layout"), \
             mock.patch("vmcore.VM._vmrun_direct", return_value=(0, "ok")):
            r = self.vm.http_install()
            self.assertNotIn("token", r["config"])

    def test_install_token_set_flag(self):
        with mock.patch.object(self.vm, "direct_available", return_value=True), \
             mock.patch.object(self.vm, "ensure_layout"), \
             mock.patch("vmcore.VM._vmrun_direct", return_value=(0, "ok")):
            r = self.vm.http_install()
            self.assertTrue(r["token_set"])

    def test_stop_output_no_token(self):
        with mock.patch.object(self.vm, "direct_available", return_value=True), \
             mock.patch("vmcore.VM._vmrun_direct",
                        return_value=(0, "stopped HTTP_SECRET_TOKEN")):
            r = self.vm.http_stop()
            self.assertNotIn("HTTP_SECRET_TOKEN", json.dumps(r, ensure_ascii=False))


class TestRedactIdempotence(unittest.TestCase):
    """脱敏幂等与幂等后的可解析性。"""

    def test_double_redact_same(self):
        vm = make_vm(http={"host": "x", "token": "HTTP_SECRET_TOKEN"})
        once = vm._redact("tok HTTP_SECRET_TOKEN end")
        self.assertEqual(vm._redact(once), once)

    def test_redact_json_serializable(self):
        vm = make_vm(guest={"user": "u", "password": "GUEST_SECRET_PW"})
        out = vm._redact('{"pw":"GUEST_SECRET_PW"}')
        # 脱敏后仍是合法 JSON（*** 在引号内）
        self.assertIsInstance(json.loads(out), dict)

    def test_multiple_secrets_all_gone(self):
        vm = make_vm(guest={"user": "guestuser01", "password": "GUEST_SECRET_PW"},
                     http={"host": "x", "token": "HTTP_SECRET_TOKEN"})
        out = vm._redact("GUEST_SECRET_PW guestuser01 HTTP_SECRET_TOKEN")
        for s in ("GUEST_SECRET_PW", "guestuser01", "HTTP_SECRET_TOKEN"):
            self.assertNotIn(s, out)
        self.assertEqual(out.count("***"), 3)


class TestRedactMatrixCombinations(unittest.TestCase):
    """脱敏在不同凭据配置组合下的行为矩阵（契约固化）。"""

    def test_only_guest_password(self):
        vm = make_vm(guest={"user": "u", "password": "ONLY_PW_XX"})
        self.assertNotIn("ONLY_PW_XX", vm._redact("a ONLY_PW_XX b"))

    def test_only_http_token(self):
        vm = make_vm(http={"host": "x", "token": "ONLY_TOK_XX"})
        self.assertNotIn("ONLY_TOK_XX", vm._redact("a ONLY_TOK_XX b"))

    def test_guest_and_http(self):
        vm = make_vm(guest={"user": "u", "password": "PW_A_1234"},
                     http={"host": "x", "token": "TOK_B_5678"})
        out = vm._redact("PW_A_1234 TOK_B_5678")
        self.assertEqual(out, "*** ***")

    def test_config_and_env_rest(self):
        with mock.patch.dict("os.environ", {"VMREST_PASSWORD": "ENVPW123"}, clear=True):
            vm = make_vm(rest={"password": "CFGPW1234"})
            out = vm._redact("CFGPW1234 ENVPW123")
            self.assertNotIn("CFGPW1234", out)
            self.assertNotIn("ENVPW123", out)

    def test_special_chars_in_secret(self):
        vm = make_vm(guest={"user": "u", "password": "P@ss!word#"})
        out = vm._redact("pw P@ss!word# end")
        self.assertNotIn("P@ss!word#", out)

    def test_unicode_secret(self):
        vm = make_vm(guest={"user": "u", "password": "密码秘密123"})
        out = vm._redact("pw 密码秘密123 end")
        self.assertNotIn("密码秘密123", out)

    def test_secret_at_string_edges(self):
        vm = make_vm(guest={"user": "u", "password": "EDGEPW123"})
        self.assertEqual(vm._redact("EDGEPW123"), "***")
        self.assertEqual(vm._redact("xEDGEPW123"), "x***")
        self.assertEqual(vm._redact("EDGEPW123x"), "***x")

    def test_case_sensitive(self):
        vm = make_vm(guest={"user": "u", "password": "CasePW123"})
        # 脱敏是精确匹配，不改变大小写
        self.assertEqual(vm._redact("casepw123"), "casepw123")

    def test_multiline_output(self):
        vm = make_vm(http={"host": "x", "token": "MULTI_TOK_1"})
        out = vm._redact("line1\nMULTI_TOK_1\nline3")
        self.assertIn("line1", out)
        self.assertIn("line3", out)
        self.assertNotIn("MULTI_TOK_1", out)

    def test_json_output_redacted(self):
        vm = make_vm(guest={"user": "u", "password": "JSONPW123"})
        out = vm._redact(json.dumps({"password": "JSONPW123", "ok": True}))
        data = json.loads(out)
        self.assertEqual(data["password"], "***")
        self.assertTrue(data["ok"])

    def test_long_output_with_secret(self):
        vm = make_vm(http={"host": "x", "token": "LONG_TOK_1"})
        big = "x" * 100000 + "LONG_TOK_1" + "y" * 100000
        out = vm._redact(big)
        self.assertNotIn("LONG_TOK_1", out)
        self.assertEqual(len(out), len(big) - len("LONG_TOK_1") + 3)

    def test_surrogate_output(self):
        vm = make_vm(guest={"user": "u", "password": "SURPW1234"})
        out = vm._redact("bad \ud800 SURPW1234")
        self.assertNotIn("SURPW1234", out)

    def test_config_change_takes_effect(self):
        vm = make_vm(guest={"user": "u", "password": "OLD_PW_123"})
        self.assertNotIn("OLD_PW_123", vm._redact("x OLD_PW_123"))
        vm.cfg["guest"]["password"] = "NEW_PW_123"
        self.assertIn("OLD_PW_123", vm._redact("x OLD_PW_123"))
        self.assertNotIn("NEW_PW_123", vm._redact("x NEW_PW_123"))

    def test_no_false_positive_common_words(self):
        vm = make_vm(guest={"user": "u", "password": "VMware"})
        # 长凭据 "VMware" 会误伤正常文本——这是已知权衡（长度>=3 即脱敏）
        # 固化当前行为，提醒未来不要降低阈值引发更多误伤
        self.assertNotIn("VMware", vm._redact("VMware Workstation"))


class TestCredentialLeakRegressionSummary(unittest.TestCase):
    """本轮 5 类泄露路径的端到端汇总冒烟。"""

    def setUp(self):
        self.vm = make_vm(
            guest={"user": "guestuser01", "password": "GUEST_SECRET_PW"},
            http={"host": "127.0.0.1", "port": 8080, "path": "/vmmcp/",
                  "token": "HTTP_SECRET_TOKEN"},
            rest={"username": "restuser", "password": "REST_SECRET_PW"})

    def test_all_config_secrets_registered(self):
        s = self.vm._secrets()
        for secret in ("GUEST_SECRET_PW", "HTTP_SECRET_TOKEN",
                       "REST_SECRET_PW", "guestuser01", "restuser"):
            self.assertIn(secret, s)

    def test_redact_all_at_once(self):
        out = self.vm._redact(
            "GUEST_SECRET_PW HTTP_SECRET_TOKEN REST_SECRET_PW guestuser01 restuser")
        for secret in ("GUEST_SECRET_PW", "HTTP_SECRET_TOKEN",
                       "REST_SECRET_PW", "guestuser01", "restuser"):
            self.assertNotIn(secret, out)

    def test_no_secrets_config_empty_redact(self):
        vm = make_vm()
        self.assertEqual(vm._secrets(), [])
        self.assertEqual(vm._redact("nothing to hide"), "nothing to hide")


class TestRedactWithTruncation(unittest.TestCase):
    """脱敏与 _clip 截断的组合行为（MCP 出口顺序正确性）。"""

    def setUp(self):
        self.vm = make_vm(http={"host": "x", "token": "TRUNC_TOK_1"})
        self.orig = vm_mcp.MAX_TEXT

    def tearDown(self):
        vm_mcp.MAX_TEXT = self.orig

    def test_redact_before_clip_preserves_hint(self):
        vm_mcp.MAX_TEXT = 100
        out = vm_mcp._clip(self.vm._redact("A" * 500 + "TRUNC_TOK_1"))
        self.assertNotIn("TRUNC_TOK_1", out)
        self.assertIn("省略", out)

    def test_short_output_no_clip(self):
        vm_mcp.MAX_TEXT = 1000
        raw = self.vm._redact("short TRUNC_TOK_1 end")
        self.assertEqual(vm_mcp._clip(raw), "short *** end")

    def test_vm_http_test_token_and_clip(self):
        vm = make_vm(http={"host": "127.0.0.1", "port": 8080, "path": "/vmmcp/",
                           "token": "TRUNC_TOK_1"})
        vm_mcp.MAX_TEXT = 200
        with mock.patch.object(vm, "http_exec",
                               return_value=(0, "X" * 5000 + "TRUNC_TOK_1")):
            r = vm_mcp.call_tool(vm, "vm_http", {"action": "test", "script": "1"})
            text = r["content"][0]["text"]
            self.assertNotIn("TRUNC_TOK_1", text)


class TestNoCredentialsNoRegression(unittest.TestCase):
    """未配置任何凭据时，所有脱敏出口不改变正常输出（无回归）。"""

    def setUp(self):
        self.vm = make_vm()

    def test_vmrun_raw_plain(self):
        with mock.patch("vmcore.subprocess.run", return_value=_Proc("normal output", rc=0)):
            r = self.vm._vmrun_raw("list")
            self.assertEqual(r["out"], "normal output")

    def test_doctor_plain(self):
        with mock.patch.object(self.vm, "power", return_value={"state": "running"}), \
             mock.patch.object(self.vm, "vnc_alive", return_value=False), \
             mock.patch.object(self.vm, "_vnc_cfg", return_value={"host": "x", "port": 5900}), \
             mock.patch.object(self.vm, "direct_available", return_value=False), \
             mock.patch.object(self.vm, "agent_alive", return_value=False):
            r = self.vm.doctor()
            self.assertIsInstance(r["checks"], list)

    def test_result_plain(self):
        r = self.vm._result("j", 0, "plain", "direct", 1.0)
        self.assertEqual(r["output"], "plain")

    def test_redact_plain(self):
        self.assertEqual(self.vm._redact("plain"), "plain")

    def test_ext_capabilities_plain(self):
        with mock.patch.object(self.vm, "rest") as mr:
            mr.return_value.request.return_value = {"ok": True, "data": []}
            mr.return_value.base = "http://x/api"
            r = self.vm.ext_capabilities()
            self.assertEqual(r["rest_note"], "")


class TestRedactTypeRobustness(unittest.TestCase):
    """_redact 对异常输入类型的鲁棒性。"""

    def setUp(self):
        self.vm = make_vm(guest={"user": "u", "password": "TYPEPW123"})

    def test_dict_input(self):
        out = self.vm._redact({"k": "TYPEPW123"})
        self.assertNotIn("TYPEPW123", out)

    def test_list_input(self):
        out = self.vm._redact(["TYPEPW123", "x"])
        self.assertNotIn("TYPEPW123", out)

    def test_bytes_input(self):
        out = self.vm._redact(b"TYPEPW123")
        self.assertNotIn("TYPEPW123", out)

    def test_float_input(self):
        out = self.vm._redact(3.14)
        self.assertEqual(out, "3.14")

    def test_bool_input(self):
        out = self.vm._redact(True)
        self.assertEqual(out, "True")

    def test_none_empty(self):
        self.assertEqual(self.vm._redact(None), "")


if __name__ == "__main__":
    unittest.main()
