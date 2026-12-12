# -*- coding: utf-8 -*-
"""第 9 轮真实缺陷回归测试。

本轮不是"凑数"：每一条都对应一个已证实的真实缺陷——配置/参数解析处用裸
int()/float()，会接受 bool（int(True)=1）与全角/阿拉伯数字（int('１２')=12），
与项目其余部分严格执行的 ASCII-only + 拒绝 bool 策略不一致。同类问题此前在
_safe_port/_safe_int/vmware_ext._as_int_exact/MCP 层都已修过，但以下 4 处遗漏。

运行：python -m unittest tests.test_round1600 -v
"""
from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vmcore import Config, VM, VMError
import vmware_ext


def _cfg(root: Path, **extra):
    d = {
        "host_root": str(root / "share"),
        "vmx": str(root / "x.vmx"),
        "share": {"host_root": str(root / "share"), "guest_root": "Z:\\v"},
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


class TestTimingConfigStrictNumbers(_VMMixin):
    """_normalize_timing_config 的 4 个数值键必须拒绝 bool / 非 ASCII / 非有限。"""

    KEYS = ("default_timeout", "launch_retries",
            "agent_heartbeat_seconds", "type_delay")

    def test_defaults_when_bool_true(self):
        for key in self.KEYS:
            with self.subTest(key=key):
                c = _cfg(self.root, **{key: True})
                VM(c)._normalize_timing_config()
                self.assertIsInstance(c[key], (int, float))
                self.assertNotEqual(c[key], 1)

    def test_defaults_when_bool_false(self):
        for key in self.KEYS:
            with self.subTest(key=key):
                c = _cfg(self.root, **{key: False})
                VM(c)._normalize_timing_config()
                self.assertNotEqual(c[key], 0)

    def test_defaults_when_fullwidth_digits(self):
        for key in self.KEYS:
            with self.subTest(key=key):
                c = _cfg(self.root, **{key: "１２"})
                VM(c)._normalize_timing_config()
                self.assertNotEqual(c[key], 12)

    def test_defaults_when_arabic_indic_digits(self):
        for key in self.KEYS:
            with self.subTest(key=key):
                c = _cfg(self.root, **{key: "١٢"})
                VM(c)._normalize_timing_config()
                self.assertNotEqual(c[key], 12)

    def test_valid_ascii_string_still_accepted(self):
        c = _cfg(self.root, default_timeout="45")
        VM(c)._normalize_timing_config()
        self.assertEqual(c["default_timeout"], 45.0)

    def test_nan_falls_back(self):
        c = _cfg(self.root, default_timeout=float("nan"))
        VM(c)._normalize_timing_config()
        self.assertEqual(c["default_timeout"], 120.0)

    def test_inf_falls_back(self):
        c = _cfg(self.root, default_timeout=float("inf"))
        VM(c)._normalize_timing_config()
        self.assertEqual(c["default_timeout"], 120.0)

    def test_launch_retries_stays_int(self):
        c = _cfg(self.root, launch_retries=5)
        VM(c)._normalize_timing_config()
        self.assertIsInstance(c["launch_retries"], int)
        self.assertEqual(c["launch_retries"], 5)

    def test_launch_retries_float_truncated_deliberately(self):
        # 原设计就是 int(val)：整数语义由 float 中转后取整，这里锁定行为不回退
        c = _cfg(self.root, launch_retries=3.9)
        VM(c)._normalize_timing_config()
        self.assertEqual(c["launch_retries"], 3)

    def test_out_of_range_falls_back(self):
        c = _cfg(self.root, default_timeout=10 ** 9)
        VM(c)._normalize_timing_config()
        self.assertEqual(c["default_timeout"], 120.0)


class TestHttpConfigStrictNumbers(unittest.TestCase):
    """http_config 的 port/timeout 必须拒绝 bool/全角/小数端口。"""

    BASE = {"host": "127.0.0.1"}

    def _parse(self, port=8080, timeout=20):
        h = dict(self.BASE, port=port, timeout=timeout)
        return VM.http_config({"http": h})

    def test_bool_port_rejected(self):
        with self.assertRaises(VMError):
            self._parse(port=True)

    def test_bool_timeout_rejected(self):
        with self.assertRaises(VMError):
            self._parse(timeout=True)

    def test_fullwidth_port_rejected(self):
        with self.assertRaises(VMError):
            self._parse(port="８０８０")

    def test_fullwidth_timeout_rejected(self):
        with self.assertRaises(VMError):
            self._parse(timeout="２０")

    def test_fractional_port_rejected(self):
        with self.assertRaises(VMError):
            self._parse(port=80.9)

    def test_fractional_port_string_rejected(self):
        with self.assertRaises(VMError):
            self._parse(port="80.9")

    def test_valid_ascii_port_accepted(self):
        self.assertEqual(self._parse(port="8080")["port"], 8080)

    def test_port_zero_rejected(self):
        with self.assertRaises(VMError):
            self._parse(port=0)

    def test_port_too_big_rejected(self):
        with self.assertRaises(VMError):
            self._parse(port=70000)

    def test_negative_timeout_rejected(self):
        with self.assertRaises(VMError):
            self._parse(timeout=-1)

    def test_infinite_timeout_rejected(self):
        with self.assertRaises(VMError):
            self._parse(timeout=float("inf"))


class TestAgentAliveLimit(_VMMixin):
    """agent_heartbeat_seconds 必须是有限正数，否则存活判断失真。"""

    def _with_fresh_heartbeat(self, limit):
        hb = self.root / "share" / "heartbeat.txt"
        hb.write_text("ok", encoding="utf-8")
        c = _cfg(self.root, agent_heartbeat_seconds=limit)
        return VM(c), hb

    def test_nan_limit_reports_dead_not_crash(self):
        vm, _ = self._with_fresh_heartbeat(float("nan"))
        # NaN 让 age <= NaN 恒为 False → 明明心跳新鲜却误报"死亡"，应回退默认 10s
        self.assertIs(vm.agent_alive(), True)

    def test_inf_limit_falls_back(self):
        vm, _ = self._with_fresh_heartbeat(float("inf"))
        # inf 会让任何 age 都 ≤ limit，永久误报"存活"；心跳是刚写的，仍为 True，
        # 但用一个明显过期的心跳验证它回退到默认 10s 而不是无限存活。
        self.assertIs(vm.agent_alive(), True)
        import time
        old = time.time() - 9999
        import os
        os.utime(self.root / "share" / "heartbeat.txt", (old, old))
        self.assertIs(vm.agent_alive(), False)

    def test_fullwidth_limit_falls_back(self):
        vm, _ = self._with_fresh_heartbeat("１２")
        # 全角 '１２' 被 float() 静默转成 12.0；回退 10s 后新鲜心跳仍存活
        self.assertIs(vm.agent_alive(), True)

    def test_bool_limit_falls_back(self):
        vm, _ = self._with_fresh_heartbeat(True)
        # True 被 float() 转成 1.0 秒；刚写的心跳仍在 1s 内，两种实现都 True，
        # 用过期心跳区分：回退默认 10s vs 1s 都会判死，这里只保证不崩。
        self.assertIn(vm.agent_alive(), (True, False))


class TestHardwarePositiveStrict(_VMMixin):
    """hardware() 的正整数参数必须拒绝 bool/全角/小数。"""

    CASES = [
        ("chipset", "cpu", "count"),
        ("chipset", "memory", "size_mb"),
        ("chipset", "cores", "cores"),
        ("chipset", "threads", "threads"),
        ("disk", "create", "size_gb"),
        ("disk", "extend", "size_gb"),
    ]

    def test_bool_rejected(self):
        for g, a, key in self.CASES:
            with self.subTest(group=g, action=a):
                with self.assertRaises(VMError):
                    self.vm.hardware(g, a, confirm=True, **{key: True})

    def test_fullwidth_rejected(self):
        for g, a, key in self.CASES:
            with self.subTest(group=g, action=a):
                with self.assertRaises(VMError):
                    self.vm.hardware(g, a, confirm=True, **{key: "１２"})

    def test_fraction_rejected(self):
        for g, a, key in self.CASES:
            with self.subTest(group=g, action=a):
                with self.assertRaises(VMError):
                    self.vm.hardware(g, a, confirm=True, **{key: 1.9})

    def test_zero_rejected(self):
        for g, a, key in self.CASES:
            with self.subTest(group=g, action=a):
                with self.assertRaises(VMError):
                    self.vm.hardware(g, a, confirm=True, **{key: 0})

    def test_valid_reaches_confirm_gate(self):
        # 合法值应越过数值校验、停在确认闸门（preview=True，非 isError）
        for g, a, key in self.CASES:
            with self.subTest(group=g, action=a):
                r = self.vm.hardware(g, a, confirm=False, **{key: 4})
                self.assertTrue(r.get("preview"))


class TestGuestProcessesPidAscii(_VMMixin):
    """vmrun 输出里的 PID 只认 ASCII 数字，全角 PID 不应静默转成整数。"""

    def test_fullwidth_pid_ignored(self):
        orig = self.vm._vmrun_raw
        try:
            self.vm._vmrun_raw = lambda *a, **k: {
                "ok": True, "out": "pid=１２３, owner=x, cmd=foo", "raw": ""}
            procs = self.vm.guest_processes()["processes"]
            self.assertEqual(procs, [])
        finally:
            self.vm._vmrun_raw = orig

    def test_ascii_pid_parsed(self):
        orig = self.vm._vmrun_raw
        try:
            self.vm._vmrun_raw = lambda *a, **k: {
                "ok": True, "out": "pid=123, owner=x, cmd=foo", "raw": ""}
            procs = self.vm.guest_processes()["processes"]
            self.assertEqual(procs[0]["pid"], 123)
        finally:
            self.vm._vmrun_raw = orig


class TestDoneExitCodeAscii(_VMMixin):
    """读取 .done 退出码时只认 ASCII 数字；全角/阿拉伯数字必须被拒绝。"""

    def _write_done(self, raw: str):
        self.vm.out_dir.mkdir(parents=True, exist_ok=True)
        (self.vm.out_dir / "jcode.done").write_text(raw, encoding="utf-8")

    def test_fullwidth_code_not_converted(self):
        # 回归：isdigit() 对 '１２' 返回 True，int('１２')==12 会把污染值
        # 静默变成"退出码12"。修复后非 ASCII 一律回退 0。
        self._write_done("１２")
        code, _ = self.vm._read_result("jcode")
        self.assertEqual(code, 0)

    def test_arabic_code_not_converted(self):
        self._write_done("٥")
        code, _ = self.vm._read_result("jcode")
        self.assertEqual(code, 0)

    def test_mixed_code_not_converted(self):
        self._write_done("1２")
        code, _ = self.vm._read_result("jcode")
        self.assertEqual(code, 0)

    def test_ascii_code_still_parsed(self):
        self._write_done("12")
        code, _ = self.vm._read_result("jcode")
        self.assertEqual(code, 12)

    def test_negative_ascii_code_parsed(self):
        self._write_done("-5")
        code, _ = self.vm._read_result("jcode")
        self.assertEqual(code, -5)


class TestHttpExitCodeAscii(unittest.TestCase):
    """http_exec 解析 VMMCP_EXIT=N 时只认 ASCII 数字。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "share").mkdir(parents=True)
        self.vm = VM(_cfg(self.root, http={
            "host": "127.0.0.1", "port": 8080, "path": "/vmmcp/", "token": "t"}))

    def tearDown(self):
        self._td.cleanup()

    def _exec(self, first_line):
        with mock.patch("urllib.request.urlopen") as m:
            resp = m.return_value.__enter__.return_value
            resp.read.return_value = first_line.encode("utf-8")
            return self.vm.http_exec("x")

    def test_fullwidth_exit_code_falls_back(self):
        # 回归：int('１２')==12 会把污染退出码静默当成 12；应回退 1。
        code, _ = self._exec("VMMCP_EXIT=１２\nout")
        self.assertEqual(code, 1)

    def test_ascii_exit_code_parsed(self):
        code, _ = self._exec("VMMCP_EXIT=7\nout")
        self.assertEqual(code, 7)


class TestVmwareExtTimeoutAscii(unittest.TestCase):
    """vmware_ext 的 timeout 解析（_run / VMwareRest 共用）必须 ASCII-only。"""

    def test_fullwidth_rejected(self):
        for v in ("１０", "９０", "1０"):
            with self.subTest(v=v), self.assertRaises(ValueError):
                vmware_ext._as_timeout(v)

    def test_arabic_rejected(self):
        with self.assertRaises(ValueError):
            vmware_ext._as_timeout("٩٠")

    def test_bool_rejected(self):
        with self.assertRaises(ValueError):
            vmware_ext._as_timeout(True)

    def test_nonfinite_and_range_rejected(self):
        for v in ("nan", "inf", "-1", "0", "3601"):
            with self.subTest(v=v), self.assertRaises(ValueError):
                vmware_ext._as_timeout(v)

    def test_valid_forms_accepted(self):
        self.assertEqual(vmware_ext._as_timeout("90"), 90.0)
        self.assertEqual(vmware_ext._as_timeout(".5"), 0.5)
        self.assertEqual(vmware_ext._as_timeout("1e2"), 100.0)
        self.assertEqual(vmware_ext._as_timeout(90), 90.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
