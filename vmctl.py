#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vmctl.py — 虚拟机操作命令行

常用：
  python vmctl.py status
  python vmctl.py shot
  python vmctl.py run examples\\demo.ps1
  python vmctl.py exec "dir C:\\"
  python vmctl.py agent install          # 装一次，之后彻底免键盘
  python vmctl.py mcp                    # 启动 MCP 服务端（stdio）
"""

import argparse
import json
import math
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from vmcore import VM, Config, VMError, VNCUnavailable
from vmtunnel import (McpTunnel, TunnelError, normalize_tunnel_config,
                      X64dbgBridge, HttpDebuggerBridge)

# CLI 数值参数只接受 ASCII 十进制浮点格式。float() 本身会接受全角/阿拉伯数字
# （float('１２３')==123.0），与 MCP 层的 ASCII-only 校验不一致——同一输入
# CLI 放行、MCP 拒绝。这里先用白名单挡住非 ASCII 写法。
_ASCII_FLOAT_RE = re.compile(
    r"\s*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\s*"
)


def finite_float(value: str) -> float:
    """argparse 类型：拒绝 NaN/Infinity 与非 ASCII 数字写法。"""
    if not isinstance(value, str):
        raise argparse.ArgumentTypeError(f"必须是数字：{value!r}")
    # 先识别 NaN/Infinity 这类字面量，给出专门的"有限数值"提示（历史测试与
    # 用户文档都依赖这个措辞），再做 ASCII 数字白名单校验。
    if value.strip().lower().lstrip("+-") in ("nan", "inf", "infinity"):
        raise argparse.ArgumentTypeError(f"必须是有限数值，不能是 NaN/Infinity：{value!r}")
    if not _ASCII_FLOAT_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"必须是数字：{value!r}")
    try:
        num = float(value)
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError(f"必须是数字：{value!r}")
    if not math.isfinite(num):
        raise argparse.ArgumentTypeError(f"必须是有限数值，不能是 NaN/Infinity：{value!r}")
    return num


def _console_safe(text: str) -> str:
    """终端可能用 GBK 等编码，孤立 surrogate / 特殊字符会 UnicodeEncodeError。"""
    if not isinstance(text, str):
        return text
    return text.encode("utf-8", "replace").decode("utf-8", "replace")


def emit(obj, as_json: bool, plain: str | None = None):
    if as_json:
        print(_console_safe(json.dumps(obj, ensure_ascii=False, indent=2, default=str)))
    else:
        rendered = plain if plain is not None else json.dumps(obj, ensure_ascii=False, indent=2)
        print(_console_safe(rendered))


def cmd_status(vm: VM, a):
    # --no-direct 不再是"假标记"：临时覆盖本次会话配置，让输出反映真实的通道选择
    if getattr(a, "no_direct", False):
        vm.cfg["prefer_direct"] = False
    st = vm.status()
    if a.json:
        emit(st, True)
        return 0
    print("虚拟机状态")
    print(f"  配置文件    : {st['vmx']}")
    print(f"  电源        : {st['power']}")
    print(f"  VNC 5900    : {'可连接' if st['vnc'] else '不可连接'}")
    print(f"  共享目录    : {vm.host_root} {'就绪' if st['share_ready'] else '缺失'}")
    print(f"  直连通道    : {'可用' if st['direct_available'] else '未配置'}"
          + ("（最快，优先使用）" if st['direct_available'] and st['prefer_direct'] else "")
          + ("  ← 已关闭（--no-direct / prefer_direct=false）"
             if not st['prefer_direct'] else ""))
    print(f"  常驻代理    : {'运行中' if st['agent_alive'] else '未运行'}"
          + (f"（心跳 {st['heartbeat_age']}s 前）" if st['heartbeat_age'] is not None else ""))
    if not st['agent_alive'] and not st['direct_available']:
        print("  提示        : 配好 guest 凭据走直连，或执行 python vmctl.py agent install")
    return 0


def cmd_shot(vm: VM, a):
    p = vm.screenshot(a.out)
    emit({"ok": True, "path": p}, a.json, p)
    return 0


# 脚本/命令的读入上限：与 vmcore.submit 的 8MB / batch 单条 1MB 对齐。
# stdin 走管道时上游可能误接一个日志文件，无上限 read() 会把 CLI 内存吃光。
_MAX_SCRIPT_BYTES = 8 * 1024 * 1024


def _read_script(vm: VM, a) -> str:
    if a.cmd:
        return "$ErrorActionPreference = 'Continue'\n" + a.cmd + "\n"
    if a.script == "-":
        # 从 stdin 读脚本也要有上限：文件分支有 8MB 检查，管道分支此前无保护，
        # 误把大文件重定向进来（`vmctl run - < huge.log`）会一次性吃光内存。
        data = sys.stdin.buffer.read(_MAX_SCRIPT_BYTES + 1)
        if len(data) > _MAX_SCRIPT_BYTES:
            raise VMError(f"stdin 脚本过大（超过 {_MAX_SCRIPT_BYTES} 字节上限）")
        return data.decode("utf-8-sig", errors="replace")
    p = Path(a.script)
    if not p.is_file():
        raise VMError(f"脚本不存在：{p}")
    # 限制脚本文件大小：误指定一个大日志/二进制文件时，read_text 会
    # 一次性吃光 CLI 内存。8MB 远超任何合理脚本。
    if p.stat().st_size > _MAX_SCRIPT_BYTES:
        raise VMError(f"脚本文件过大（{p.stat().st_size} 字节，上限 8MB）：{p}")
    return p.read_text(encoding="utf-8-sig")


def cmd_run(vm: VM, a):
    script = _read_script(vm, a)
    if not script.strip():
        raise VMError("脚本内容为空，没有可执行命令")
    kw = dict(timeout=a.timeout, prefer_agent=not a.no_agent, retries=a.retries)
    # --no-direct / --direct-only 只在前缀选项存在时才透传，兼容旧的 exec lambda。
    if hasattr(a, "no_direct"):
        kw["no_direct"] = a.no_direct
    if getattr(a, "direct_only", False):
        kw["prefer_agent"] = False
        kw["direct_only"] = True
    r = vm.run(script, **kw)
    if a.json:
        emit(r, True)
    else:
        # 去掉 r.ps1 的 === job: / === exit: 标记行，job 信息在下面这行里
        print(VM._strip_markers(r["output"]).rstrip())
        print(f"--- ok={r['ok']} exit={r['exit_code']} mode={r['mode']} "
              f"job={r['job']} {r['elapsed']}s", file=sys.stderr)
    return 0 if r["ok"] else 1


def cmd_type(vm: VM, a):
    vm.type_text(a.text, delay=a.delay)
    emit({"ok": True, "typed": a.text}, a.json, f"已输入 {len(a.text)} 个字符")
    return 0


def cmd_paste(vm: VM, a):
    vm.paste_text(a.text)
    emit({"ok": True, "pasted": a.text}, a.json, f"已粘贴 {len(a.text)} 个字符（支持中文）")
    return 0


def cmd_key(vm: VM, a):
    vm.key(a.spec)
    emit({"ok": True, "key": a.spec}, a.json, f"已发送 {a.spec}")
    return 0


def cmd_click(vm: VM, a):
    vm.click(a.x, a.y, a.button)
    emit({"ok": True, "x": a.x, "y": a.y}, a.json, f"已点击 ({a.x},{a.y})")
    return 0


def cmd_power(vm: VM, a):
    r = vm.power(a.action)
    emit(r, a.json, json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 1


def cmd_agent(vm: VM, a):
    if a.action == "install":
        r = vm.agent_install(timeout=a.timeout)
    elif a.action == "stop":
        r = vm.agent_stop()
    elif a.action == "autostart":
        r = vm.agent_autostart(enable=True)
    elif a.action == "noautostart":
        r = vm.agent_autostart(enable=False)
    elif a.action == "autostart-status":
        r = vm.agent_autostart_status()
    else:
        alive = vm.agent_alive()
        hb = vm.host_root / "heartbeat.txt"
        r = {"ok": True, "alive": alive,
             "heartbeat_age": round(time.time() - hb.stat().st_mtime, 1) if hb.is_file() else None}
        ast = vm.agent_autostart_status()
        r["autostart"] = ast.get("enabled")
    emit(r, a.json, json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 1


def cmd_doctor(vm: VM, a):
    r = vm.doctor(fix_agent=a.fix)
    if a.json:
        emit(r, True)
        return 0 if r["ok"] else 1
    print("虚拟机链路自检")
    for c in r["checks"]:
        mark = "OK" if c["ok"] else "!!"
        print(f"  [{mark}] {c['name']:<10} {c['detail']}")
    print(f"\n通过 {r['passed']}/{r['total']} 项")
    if r.get("fixed") is not None:
        print(f"自动修复代理: {r['fixed'].get('message', r['fixed'])}")
    if r["suggestions"]:
        print("修复建议:")
        print("\n".join(r["suggestions"]))
    print("结论：" + ("全部正常，可以开始调试。" if r["ok"] else "存在问题，按上面建议处理。"))
    return 0 if r["ok"] else 1


def cmd_put(vm: VM, a):
    r = vm.put(a.local, a.name)
    emit(r, a.json, json.dumps(r, ensure_ascii=False, indent=2))
    return 0


def cmd_get(vm: VM, a):
    r = vm.get(a.path, a.out)
    emit(r, a.json, json.dumps(r, ensure_ascii=False, indent=2))
    return 0


def cmd_history(vm: VM, a):
    r = vm.history(limit=a.limit)
    if a.json:
        emit(r, True)
        return 0
    if not r["items"]:
        print("还没有完成的任务记录。")
        return 0
    print(f"最近 {len(r['items'])} 个任务（共 {r['count']} 个）：")
    for it in r["items"]:
        mark = "OK" if it["exit_code"] == 0 else "!!"
        print(f"  [{mark}] {it['time']}  {it['job']}  exit={it['exit_code']}")
        if it["preview"]:
            print(f"         {it['preview']}")
    print("\n用 vmctl result <job> 查看完整输出")
    return 0


def cmd_result(vm: VM, a):
    r = vm.result(a.job, head=getattr(a, "head", 0), tail=getattr(a, "tail", 0))
    if a.json:
        emit(r, True)
    else:
        print(VM._strip_markers(r["output"]).rstrip())
        print(f"--- job={r['job']} exit={r['exit_code']}", file=sys.stderr)
    return 0 if r["ok"] else 1


def cmd_clean(vm: VM, a):
    r = vm.clean(hours=a.hours, dry_run=a.dry_run, keep=a.keep)
    if a.json:
        emit(r, True)
        return 0
    verb = "可清理" if a.dry_run else "已清理"
    print(f"{verb} {r['removed']} 个过期结果文件。")
    for name in r["files"][:10]:
        print(f"  {name}")
    if len(r["files"]) > 10:
        print(f"  ... 还有 {len(r['files']) - 10} 个")
    print(r["hint"])
    return 0


def cmd_launch(vm: VM, a):
    vm.ensure_layout()
    if a.agent:
        vm.launch_agent()
        msg = f"已请求启动代理 {vm.share['agent_launcher']}"
    else:
        vm.launch()
        msg = f"已触发启动器 {vm.share['launcher']}"
    emit({"ok": True, "message": msg}, a.json, msg)
    return 0


# ---- 扩展接口：快照 / 文件 / 进程 / 网络 / 设备 / 变量 / 批量 ----
def _emit_r(vm, a, r):
    emit(r, a.json, json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 1


def cmd_snapshot(vm: VM, a):
    act = a.action
    if act == "list":
        r = vm.snapshot_list()
    elif act == "create":
        r = vm.snapshot_create(a.name)
    elif act == "revert":
        r = vm.snapshot_revert(a.name, confirm=a.confirm)
    elif act == "delete":
        r = vm.snapshot_delete(a.name, confirm=a.confirm, and_children=a.children)
    else:
        raise VMError(f"不支持的快照操作：{act}")
    return _emit_r(vm, a, r)


def cmd_pause(vm: VM, a):
    return _emit_r(vm, a, vm.pause(resume=a.resume))


def cmd_gexec(vm: VM, a):
    """客户机文件/目录操作，统一入口。"""
    act = a.action
    if act == "exists":
        r = vm.guest_file_exists(a.path)
    elif act == "dir-exists":
        r = vm.guest_dir_exists(a.path)
    elif act == "ls":
        r = vm.guest_list_dir(a.path)
    elif act == "put":
        # 兼容两种写法：gx put <本机源> <客机目标>  或  gx put <客机目标> --local <本机源>
        if getattr(a, "local", None):
            r = vm.guest_copy_to(a.local, a.path, confirm=a.confirm)
        else:
            r = vm.guest_copy_to(a.path, a.target, confirm=a.confirm)
    elif act == "get":
        # gx get <客机源> <本机目标>  或  gx get <客机源> --local <本机目标>
        dst = getattr(a, "local", None) or a.target
        r = vm.guest_copy_from(a.path, dst, confirm=a.confirm)
    elif act == "rm":
        r = vm.guest_file_delete(a.path, confirm=a.confirm)
    elif act == "mkdir":
        r = vm.guest_mkdir(a.path, confirm=a.confirm)
    elif act == "rmdir":
        r = vm.guest_rmdir(a.path, confirm=a.confirm)
    elif act == "rename":
        r = vm.guest_rename(a.path, a.target, confirm=a.confirm)
    else:
        raise VMError(f"不支持的文件操作：{act}")
    return _emit_r(vm, a, r)


def cmd_ps(vm: VM, a):
    if a.action == "kill":
        r = vm.guest_kill(a.pid, confirm=a.confirm)
    else:
        r = vm.guest_processes()
        if not a.json and r["ok"]:
            print(f"客户机进程 {r['count']} 个：")
            for p in r["processes"][:40]:
                print(f"  {p['pid']:>6}  {p['owner'][:24]:<24} {p['cmd'][:60]}")
            if len(r["processes"]) > 40:
                print(f"  ... 还有 {len(r['processes']) - 40} 个，用 --json 查看全部")
            return 0
    return _emit_r(vm, a, r)


def cmd_net(vm: VM, a):
    act = a.action
    if act == "ip":
        r = vm.guest_ip(wait=a.wait)
    elif act == "host-networks":
        r = vm.host_networks()
    elif act == "tools":
        r = vm.tools_state()
    elif act == "pf-list":
        r = vm.port_forward_list(a.network)
    elif act == "pf-set":
        r = vm.port_forward_set(a.network, a.protocol, a.host_port, a.guest_ip,
                                a.guest_port, a.description or "", confirm=a.confirm)
    elif act == "pf-del":
        r = vm.port_forward_delete(a.network, a.protocol, a.host_port, confirm=a.confirm)
    else:
        raise VMError(f"不支持的网络操作：{act}")
    return _emit_r(vm, a, r)


def cmd_var(vm: VM, a):
    if a.action == "get":
        r = vm.variable_read(a.name, scope=a.scope)
    elif a.action == "set":
        r = vm.variable_write(a.name, a.value, scope=a.scope, confirm=a.confirm)
    else:
        raise VMError(f"不支持的变量操作：{a.action}")
    return _emit_r(vm, a, r)


def cmd_device(vm: VM, a):
    return _emit_r(vm, a, vm.device_switch(a.name, connect=(a.action == "connect"),
                                          confirm=a.confirm))


def _split_ps_commands(text: str) -> list[str]:
    """按分号切多条命令，但保留引号内和反引号转义的分号。

    旧实现直接 split(';')，`vmctl batch "Write-Output 'a;b'; whoami"` 会被切成
    4 条残缺命令（`'a`、`b'`），在客户机里直接语法错误。PowerShell 用反引号转义，
    这里同时照顾单/双引号与 `; 两种情形；不追求完整语法解析，只解决切分。
    """
    out: list[str] = []
    buf: list[str] = []
    quote = None
    quote_at = -1
    escaped = False
    for i, ch in enumerate(text):
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        # PowerShell 单引号里反引号是普通字符，只有双引号/裸字符串才转义。
        if ch == "`" and quote != "'":
            buf.append(ch)
            escaped = True
            continue
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            quote_at = i
            buf.append(ch)
            continue
        if ch == ";":
            cmd = "".join(buf).strip()
            if cmd:
                out.append(cmd)
            buf = []
            continue
        buf.append(ch)
    if escaped:
        raise ValueError(f"命令末尾有未完成的反引号转义（位置 {len(text)}）")
    if quote:
        raise ValueError(f"引号未闭合：{quote} 起始于位置 {quote_at}；"
                         "客户机会把剩余命令当成字符串，语法错误更难定位")
    cmd = "".join(buf).strip()
    if cmd:
        out.append(cmd)
    return out


def cmd_batch(vm: VM, a):
    if a.commands:
        # 优先按行，其次按分号拆（避开引号内的分号）
        cmds = [ln.strip() for ln in a.commands.splitlines() if ln.strip()]
        if len(cmds) == 1 and ";" in cmds[0]:
            try:
                cmds = _split_ps_commands(cmds[0])
            except ValueError as e:
                print(f"批量命令切分失败：{e}", file=sys.stderr)
                return 2
    else:
        # stdin 批量命令也要限长：与 _read_script 同一上限，避免误接大文件。
        data = sys.stdin.buffer.read(_MAX_SCRIPT_BYTES + 1)
        if len(data) > _MAX_SCRIPT_BYTES:
            print(f"批量命令输入过大（超过 {_MAX_SCRIPT_BYTES} 字节上限）", file=sys.stderr)
            return 2
        cmds = [ln.strip() for ln in data.decode("utf-8-sig", errors="replace").splitlines()
                if ln.strip()]
    if not cmds:
        print("批量命令为空，没有可执行的命令", file=sys.stderr)
        return 2
    r = vm.batch(cmds, timeout=a.timeout, stop_on_error=a.stop_on_error, parallel=a.parallel)
    if a.json:
        emit(r, True)
    else:
        for i, x in enumerate(r["results"], 1):
            print(f"--- [{i}/{r['count']}] {x['command']}  ok={x['ok']} mode={x['mode']}")
            if x["output"]:
                print(x["output"])
        print(f"--- 成功 {r['succeeded']}/{r['count']}  {r['elapsed']}s", file=sys.stderr)
    return 0 if r["ok"] else 1


def cmd_http(vm: VM, a):
    act = a.action
    if act == "status":
        h = vm.http_config(vm.cfg)
        if not h:
            emit({"ok": False, "error": "未配置 http 通道"}, a.json)
            return 2
        h = dict(h)
        token_set = bool(h.get("token"))
        h.pop("token", None)  # 凭据只在 config.json 里，不输出到终端/日志
        h["token_set"] = token_set
        h["alive"] = vm.http_alive()
        emit(h, a.json, f"HTTP 通道 {h['host']}:{h['port']} "
             + ("在线" if h["alive"] else "离线（vmctl http install 部署）")
             + "（token 见 config.json）")
        return 0 if h["alive"] else 2
    if act == "install":
        r = vm.http_install()
        emit(r, a.json, r.get("output") or ("已部署 HTTP 通道" if r["ok"] else r.get("error", "部署失败")))
        return 0 if r["ok"] else 2
    if act == "stop":
        r = vm.http_stop()
        emit(r, a.json, r.get("output", ""))
        return 0 if r["ok"] else 2
    if act == "test":
        if not vm.http_alive():
            emit({"ok": False, "error": "HTTP 通道不在线"}, a.json)
            return 2
        import time
        t = time.time()
        code, out = vm.http_exec(a.script or "'http-ok-' + $env:COMPUTERNAME")
        r = {"ok": code == 0, "exit_code": code, "output": out.strip(),
             "elapsed": round(time.time() - t, 3)}
        emit(r, a.json, f"exit={code} {out.strip()} ({r['elapsed']}s)")
        return 0 if code == 0 else 2
    return 2


def cmd_relax(vm: VM, a):
    r = vm.relax_security(restore=a.restore)
    emit(r, a.json, r.get("output") or ("已还原防护" if a.restore else "已关闭防护"))
    if a.json:
        pass
    else:
        print(r.get("hint", ""), file=sys.stderr)
    return 0 if r["ok"] else 2


def cmd_setup(vm: VM, a):
    r = vm.setup_debug(relax=not a.no_relax, install_http=not a.no_http,
                       install_agent=not a.no_agent)
    if a.json:
        emit(r, True)
    else:
        for s in r["steps"]:
            print(f"  [{'OK' if s['ok'] else '!!'}] {s['step']}: {s['detail'][:120]}")
        print(r.get("hint", ""))
    return 0 if r["ok"] else 2


def cmd_tools(vm: VM, a):
    r = vm.setup_tools(action=a.action, tools_relative=a.tools,
                       launcher_name=a.launcher,
                       no_map=a.no_map, no_trust=a.no_trust,
                       no_shortcuts=a.no_shortcuts, no_verify=a.no_verify)
    if a.json:
        emit(r, True)
    else:
        print(f"工具目录: {r.get('tools_root') or '未找到'}")
        print(f"工具数: {r.get('tool_count', 0)}  验证: {r.get('verified', 0)} "
              f"可用 {r.get('ok_count', 0)} 失败 {r.get('fail_count', 0)}")
        for s in r.get("steps", []):
            print(f"  - {s}")
        for f in r.get("failed", []):
            print(f"  [!!] {f}")
        print(r.get("hint", ""))
    return 0 if r.get("ok") else 2


def cmd_mcp(vm: VM, a):
    from vm_mcp import serve
    serve(vm)
    return 0


# ---- 扩展后端 CLI（v3.0：VM 生命周期 / 硬件 / Tools / 模板 / REST） ----
def _ext_emit(r, a, ok_key="ok"):
    emit(r, a.json)
    return 0 if r.get(ok_key, False) else 2


def cmd_caps(vm: VM, a):
    return _ext_emit(vm.ext_capabilities(), a)


def cmd_vmlist(vm: VM, a):
    r = vm.vm_list(source=a.source)
    if a.json:
        emit(r, True)
    else:
        print(f"共 {r['count']} 台（当前目标：{r.get('active')}）")
        for v in r["vms"]:
            mark = "*" if v.get("running") else " "
            print(f" {mark} {v['name']:<28} [{v['source']:<7}] {v.get('path','')}")
        print(r.get("hint", ""))
    return 0 if r.get("ok") else 2


def cmd_vmuse(vm: VM, a):
    r = vm.vm_use(a.target)
    if a.json:
        emit(r, True)
    else:
        print(r.get("message") or r.get("error"))
        if r.get("hint"):
            print(r["hint"])
        if r.get("available"):
            print("可选：" + ", ".join(r["available"]))
    return 0 if r.get("ok") else 2


def cmd_hw(vm: VM, a):
    """硬件配置：python vmctl.py hw <group> <action> [--label X] [--value Y] [--confirm]"""
    # 数字参数收集
    nums = {k: getattr(a, k, 0) for k in
            ("count", "size_mb", "cores", "threads", "size_gb", "disk_type")}
    # 未传 --confirm 时只预览，与 MCP 一致（大小写归一化，防 QUERY 误判）
    if not a.confirm and str(a.action).strip().lower() not in ("query",):
        would = f"hw {a.group} {a.action}"
        emit({"ok": False, "preview": True, "would_do": would,
              "message": f"[预览] 将修改虚拟机硬件配置。加 --confirm 执行。"}, a.json)
        return 0
    r = vm.hardware(a.group, a.action, label=a.label or "", value=a.value or "",
                    filepath=a.filepath or "", adapter=a.adapter or "scsi",
                    key=a.key or "", confirm=a.confirm, **nums)
    return _ext_emit(r, a)


def cmd_lifecycle(vm: VM, a):
    """生命周期：python vmctl.py lifecycle clone <dest> [--linked] [--confirm]"""
    if not a.confirm:
        emit({"ok": False, "preview": True,
              "message": f"[预览] lifecycle/{a.action}。加 --confirm 执行。"}, a.json)
        return 0
    if a.action == "clone":
        if not a.dest:
            print("clone 需要目标路径", file=sys.stderr); return 2
        r = vm.vm_clone(a.dest, "linked" if a.linked else "full", a.snapshot or "", a.name or "",
                        confirm=a.confirm)
    elif a.action == "create":
        if not a.name or not a.dest:
            print("create 需要 --name 和目标目录（位置参数）", file=sys.stderr); return 2
        r = vm.vm_create(a.name, a.dest, a.guest_type, confirm=a.confirm)
    else:
        r = vm.vm_upgrade(confirm=a.confirm)
    return _ext_emit(r, a)


def cmd_toolsx(vm: VM, a):
    if a.action in ("install", "upgrade") and not a.confirm:
        emit({"ok": False, "preview": True,
              "message": f"[预览] Tools {a.action}。加 --confirm 执行。"}, a.json)
        return 0
    return _ext_emit(vm.tools_action(a.action, confirm=a.confirm), a)


def cmd_tpl(vm: VM, a):
    if not a.confirm:
        emit({"ok": False, "preview": True,
              "message": f"[预览] 模板 {a.action}。加 --confirm 执行。"}, a.json)
        return 0
    r = vm.template_action(a.action, template_path=a.template, name=a.name or "",
                           dest_path=a.dest or "", confirm=a.confirm)
    return _ext_emit(r, a)


def cmd_restx(vm: VM, a):
    """REST：python vmctl.py restx <group> <action> [选项] [--confirm]"""
    act = str(a.action).strip().lower()
    if act in ("delete", "clone", "create", "set", "update") and not a.confirm:
        emit({"ok": False, "preview": True,
              "message": f"[预览] REST {a.group}/{a.action}。加 --confirm 执行。"}, a.json)
        return 0
    r = vm.rest_action(a.group, a.action,
                       confirm=a.confirm,
                       vm_id=a.vm_id or "", name=a.name or "", state=a.state or "",
                       nic_type=a.nic_type, index=a.index or 0, cpu=a.cpu or 0,
                       memory_mb=a.memory or 0, folder_id=a.folder_id or "",
                       host_path=a.host_path or "", vmnet=a.vmnet or "",
                       protocol=a.protocol, port=a.port or 0, guest_ip=a.guest_ip or "",
                       guest_port=a.guest_port or 0)
    return _ext_emit(r, a)


def cmd_mcpbridge(vm: VM, a):
    """把客户机内 127.0.0.1 的 MCP（如 IDA Nexus 动态端口）转发到宿主机本地端口。"""
    overrides = {k: getattr(a, k) for k in (
        "target_host", "target_port", "listen_port", "local_port",
        "local_host", "guest_host", "bind_ip") if getattr(a, k, None) is not None}
    act = str(a.action).strip().lower()
    # --auto-port：自动发现客户机 IDA Nexus 的动态端口，作为 target_port
    if getattr(a, "auto_port", False) and act in ("start", "status"):
        probe = McpTunnel(vm, overrides or None)
        found = probe.discover()
        if found.get("ok") and found.get("target_port"):
            overrides["target_port"] = found["target_port"]
        elif act == "start":
            r = {"ok": False, "hint": found.get("hint", "自动发现端口失败")}
            if a.json:
                emit(r, True)
            else:
                print("错误：" + r["hint"], file=sys.stderr)
            return 2
    tun = McpTunnel(vm, overrides or None)
    if act == "config":
        r = {"ok": True, "config": tun.cfg,
             "usage": "1) mcpbridge discover（找 IDA Nexus 动态端口）"
                      "  2) mcpbridge start [--target-port 端口]"
                      "  3) mcpbridge serve（另开终端）"
                      "  4) MCP 客户端指向 local 地址；Bearer token 原样透传"}
    elif act == "discover":
        r = tun.discover()
    elif act == "status":
        r = tun.status()
    elif act == "start":
        # auto-port 模式下强制重启 relay，确保转发目标端口是最新发现的
        r = tun.start(force=getattr(a, "auto_port", False))
    elif act == "stop":
        r = tun.stop()
    else:  # serve
        st = tun.status()
        if not st.get("guest_relay_reachable"):
            print("错误：客户机 relay 未监听，请先执行 mcpbridge start", file=sys.stderr)
            return 2
        print(f"MCP 桥转发中：{tun.cfg['local_host']}:{tun.cfg['local_port']} "
              f"-> {tun._guest_host()}:{tun.cfg['listen_port']} "
              f"-> {tun.cfg['target_host']}:{tun.cfg['target_port']}", file=sys.stderr)
        print("把 WorkBuddy/AI 客户端的 MCP URL 指向上面的本地地址（Ctrl+C 退出）。",
              file=sys.stderr)
        try:
            tun.serve_forever()
        except KeyboardInterrupt:
            return 0
        return 0
    if a.json:
        emit(r, True)
    else:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 2


def cmd_x64dbg(vm: VM, a):
    """管理客户机内 x64dbg-mcp 的 stdio→TCP 桥接器（供宿主机 MCP 客户端连接）。"""
    overrides = {}
    for k in ("bridge_port", "bind_ip", "python", "module", "remote_dir"):
        v = getattr(a, k, None)
        if v is not None:
            overrides[k] = v
    bridge = X64dbgBridge(vm, overrides or None)
    act = str(a.action).strip().lower()
    if act == "status":
        r = bridge.status()
    elif act == "start":
        r = bridge.start(force=getattr(a, "force", False))
    elif act == "stop":
        r = bridge.stop()
    elif act == "config":
        r = {"ok": True, "config": bridge.cfg,
             "endpoint": f"{bridge._guest_host()}:{bridge.cfg['bridge_port']}",
             "usage": "1) 客户机安装 x64dbg-mcp 插件 + Python 包（见 README）"
                      "  2) 宿主机 vmctl x64dbg start"
                      "  3) MCP 客户端连 http://<guest_ip>:25132"}
    else:
        r = {"ok": False, "hint": f"未知操作：{act}"}
    if a.json:
        emit(r, True)
    else:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 2


def cmd_httpdbg(vm: VM, a):
    """管理客户机内 exe 型 stdio MCP（HTTP Debugger）的 stdio→TCP 桥接器。"""
    overrides = {}
    for k in ("bridge_port", "bind_ip", "python", "command", "remote_dir"):
        v = getattr(a, k, None)
        if v is not None:
            overrides[k] = v
    cmd_args = getattr(a, "cmd_arg", None)
    if cmd_args:
        overrides["cmd_args"] = cmd_args
    bridge = HttpDebuggerBridge(vm, overrides or None)
    act = str(a.action).strip().lower()
    if act == "status":
        r = bridge.status()
    elif act == "start":
        r = bridge.start(force=getattr(a, "force", False))
    elif act == "setup":
        r = bridge.setup()
    elif act == "stop":
        r = bridge.stop()
    elif act == "config":
        gh = bridge._guest_host()
        port = bridge.cfg["bridge_port"]
        ui_exe = bridge._interactive_path(bridge.cfg["command"])
        # HTTP Debugger UI 的「其他客户端」页给的是客户机交互会话里的 stdio 路径
        # (Z:\D\...)；宿主机 MCP 客户端不能直接 spawn 客户机进程，必须走本工具的 TCP 桥。
        # 两种配置都列出来，避免用户把 Z: 路径填到宿主机客户端后报找不到文件。
        cc = {
            "in_guest_stdio": {
                "server_name": "http-debugger",
                "command": ui_exe,
                "args": [],
                "transport": "stdio",
                "note": "客户机交互会话里的客户端用；Z: 由 VMware Tools 映射，setup 会自动补回",
            },
            "host_tcp": {
                "url": f"http://{gh}:{port}",
                "protocol": "stdio-over-TCP (newline-delimited JSON-RPC)",
                "note": "宿主机 MCP 客户端连这里；不要填 Z: 路径",
            },
            "claude_code": f'claude mcp add -s user http-debugger -- "{ui_exe}"',
            "codex_toml": (
                "[mcp_servers.http-debugger]\n"
                f'command = "{ui_exe.replace(chr(92), chr(92) * 2)}"\n'
                "args = []"
            ),
        }
        mode = str(getattr(a, "mode", "bridge") or "bridge").strip().lower()
        selected = {
            "bridge": {"host_tcp": cc["host_tcp"]},
            "claude": {"claude_code": cc["claude_code"], "host_tcp": cc["host_tcp"]},
            "codex": {"codex_toml": cc["codex_toml"], "host_tcp": cc["host_tcp"]},
            "other": {"in_guest_stdio": cc["in_guest_stdio"], "host_tcp": cc["host_tcp"]},
        }.get(mode)
        if selected is None:
            r = {"ok": False, "hint": f"未知客户端模式：{mode}"}
        else:
            r = {
                "ok": True,
                "mode": mode,
                "selected": selected,
                "config": bridge.cfg,
                "endpoint": f"{gh}:{port}",
                "usage": "1) 客户机运行 HTTP Debugger 并启用 MCP"
                         "  2) 宿主机 vmctl httpdbg setup（全自动，无需选模式）"
                         "  3) MCP 客户端连 http://<guest_ip>:25133",
                "client_config": cc,
            }
    else:
        r = {"ok": False, "hint": f"未知操作：{act}"}
    if a.json:
        emit(r, True)
    else:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 2


def _add_common(sp):
    """让 --json / --config / -v 在子命令后面也能写。default=SUPPRESS 避免覆盖顶层值。"""
    sp.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 输出")
    sp.add_argument("--config", default=argparse.SUPPRESS, help="配置文件路径")
    sp.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS, help="调试日志")


def build_parser():
    p = argparse.ArgumentParser(
        prog="vmctl",
        description="VMware Workstation 虚拟机操作工具（VNC + 共享盘双通道）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--config", help="配置文件路径（默认同目录 config.json）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出，便于程序调用")
    p.add_argument("-v", "--verbose", action="store_true", help="打印调试信息到 stderr")
    from vm_mcp import SERVER_NAME, SERVER_VERSION
    p.add_argument("--version", action="version",
                   version=f"{SERVER_NAME} {SERVER_VERSION} (vmctl)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("status", help="查看虚拟机/通道/代理状态")
    s.add_argument("--no-direct", action="store_true",
                   help="本次会话临时关闭直连通道，输出反映真实的通道选择")
    _add_common(s)
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("shot", help="截屏")
    s.add_argument("-o", "--out", help="保存路径")
    _add_common(s)
    s.set_defaults(func=cmd_shot)

    s = sub.add_parser("run", help="在虚拟机里执行 PowerShell 脚本")
    s.add_argument("script", nargs="?", help="脚本路径，或 - 表示从标准输入读取")
    s.add_argument("--cmd", help="直接给一条命令（与 script 二选一）")
    s.add_argument("--timeout", type=finite_float, help="超时秒数")
    s.add_argument("--retries", type=int, help="VNC 触发重试次数")
    s.add_argument("--no-agent", action="store_true", help="禁用常驻代理通道")
    s.add_argument("--no-direct", action="store_true", help="禁用直连通道，强制走 agent/vnc")
    s.add_argument("--direct-only", action="store_true", help="只用直连通道，失败即报错不降级")
    _add_common(s)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("exec", help="执行一条命令（run --cmd 的简写）")
    s.add_argument("command")
    s.add_argument("--timeout", type=finite_float)
    s.add_argument("--no-agent", action="store_true")
    s.add_argument("--no-direct", action="store_true", help="禁用直连通道")
    s.add_argument("--direct-only", action="store_true", help="只用直连通道")
    _add_common(s)
    s.set_defaults(func=lambda vm, a: cmd_run(vm, argparse.Namespace(
        script=None, cmd=a.command, timeout=a.timeout,
        no_agent=a.no_agent, no_direct=a.no_direct, direct_only=a.direct_only,
        retries=None, json=a.json)))

    s = sub.add_parser("type", help="向当前焦点窗口逐字符输入文字（仅 ASCII）")
    s.add_argument("text")
    s.add_argument("--delay", type=finite_float, help="每字符间隔秒数")
    _add_common(s)
    s.set_defaults(func=cmd_type)

    s = sub.add_parser("paste", help="通过剪贴板粘贴文字（支持中文和长文本，更快更稳）")
    s.add_argument("text")
    _add_common(s)
    s.set_defaults(func=cmd_paste)

    s = sub.add_parser("key", help="发送组合键，如 win-r / ctrl-a / alt-f4")
    s.add_argument("spec")
    _add_common(s)
    s.set_defaults(func=cmd_key)

    s = sub.add_parser("click", help="鼠标点击")
    s.add_argument("x", type=int)
    s.add_argument("y", type=int)
    s.add_argument("--button", type=int, default=1)
    _add_common(s)
    s.set_defaults(func=cmd_click)

    s = sub.add_parser("power", help="电源操作")
    s.add_argument("action", choices=["start", "stop", "reset", "suspend", "status"])
    _add_common(s)
    s.set_defaults(func=cmd_power)

    s = sub.add_parser("agent", help="常驻代理")
    s.add_argument("action", choices=["install", "stop", "status",
                                      "autostart", "noautostart", "autostart-status"])
    s.add_argument("--timeout", type=finite_float, default=30)
    _add_common(s)
    s.set_defaults(func=cmd_agent)

    s = sub.add_parser("doctor", help="一键自检整条链路（配置/电源/VNC/共享盘/代理/执行）")
    s.add_argument("--fix", action="store_true", help="自检时自动尝试修复代理")
    _add_common(s)
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("put", help="把文件放进共享盘（虚拟机可直接读）")
    s.add_argument("local")
    s.add_argument("name", nargs="?")
    _add_common(s)
    s.set_defaults(func=cmd_put)

    s = sub.add_parser("get", help="从共享盘取文件到本机")
    s.add_argument("path")
    s.add_argument("-o", "--out")
    _add_common(s)
    s.set_defaults(func=cmd_get)

    s = sub.add_parser("history", help="查看最近的执行记录")
    s.add_argument("-n", "--limit", type=int, default=10, help="显示条数")
    _add_common(s)
    s.set_defaults(func=cmd_history)

    s = sub.add_parser("result", help="回看某个 job 的完整输出")
    s.add_argument("job", help="job 名或前缀")
    s.add_argument("--head", type=int, default=0, help="只取前 N 个字符")
    s.add_argument("--tail", type=int, default=0, help="只取后 N 个字符（日志排查常用）")
    _add_common(s)
    s.set_defaults(func=cmd_result)

    s = sub.add_parser("clean", help="清理过期的任务残留（只清 out/ 过期文件）")
    s.add_argument("--hours", type=finite_float, default=24, help="清理多少小时前的，默认 24")
    s.add_argument("--keep", type=int, default=20, help="保留最近 N 个任务，默认 20")
    s.add_argument("--dry-run", action="store_true", help="只列出不删除")
    _add_common(s)
    s.set_defaults(func=cmd_clean)

    s = sub.add_parser("launch", help="仅触发一次执行（调试用）")
    s.add_argument("--agent", action="store_true", help="改为启动常驻代理")
    _add_common(s)
    s.set_defaults(func=cmd_launch)

    s = sub.add_parser("mcp", help="启动 MCP 服务端（stdio）")
    _add_common(s)
    s.set_defaults(func=cmd_mcp)

    # ---- 扩展接口 ----
    s = sub.add_parser("snapshot", help="快照管理")
    s.add_argument("action", choices=["list", "create", "revert", "delete"])
    s.add_argument("name", nargs="?", help="快照名（list 时省略）")
    s.add_argument("--confirm", action="store_true", help="确认执行破坏性操作")
    s.add_argument("--children", action="store_true", help="delete 时连同子快照一起删")
    _add_common(s); s.set_defaults(func=cmd_snapshot)

    s = sub.add_parser("pause", help="暂停/继续虚拟机")
    s.add_argument("--resume", action="store_true", help="继续（默认暂停）")
    _add_common(s); s.set_defaults(func=cmd_pause)

    s = sub.add_parser("gx", help="客户机文件/目录操作（走 vmrun 凭据，不经共享盘）")
    s.add_argument("action", choices=["exists", "dir-exists", "ls", "put", "get",
                                      "rm", "mkdir", "rmdir", "rename"])
    s.add_argument("path", help="客户机路径；put 时为本机路径，get 时为客机路径")
    s.add_argument("target", nargs="?", help="rename 的新名字")
    s.add_argument("--local", help="put/get 的另一端本机路径")
    s.add_argument("--confirm", action="store_true", help="确认执行（覆盖/删除/创建）")
    _add_common(s); s.set_defaults(func=cmd_gexec)

    s = sub.add_parser("ps", help="客户机进程列表 / 结束进程")
    s.add_argument("action", nargs="?", default="list", choices=["list", "kill"])
    s.add_argument("pid", nargs="?", type=int, help="kill 时的进程 PID")
    s.add_argument("--confirm", action="store_true", help="确认结束进程")
    _add_common(s); s.set_defaults(func=cmd_ps)

    s = sub.add_parser("net", help="网络/Tools 查询与端口转发")
    s.add_argument("action", choices=["ip", "host-networks", "tools", "pf-list", "pf-set", "pf-del"])
    s.add_argument("--network", help="虚拟网络名，如 vmnet8")
    s.add_argument("--protocol", default="tcp", help="协议 tcp/udp")
    s.add_argument("--host-port", type=int, dest="host_port", help="主机端口")
    s.add_argument("--guest-ip", dest="guest_ip", help="客户机 IP")
    s.add_argument("--guest-port", type=int, dest="guest_port", help="客户机端口")
    s.add_argument("--description", help="转发描述")
    s.add_argument("--wait", action="store_true", help="ip 操作时等待客户机获取 IP")
    s.add_argument("--confirm", action="store_true", help="确认修改端口转发")
    _add_common(s); s.set_defaults(func=cmd_net)

    s = sub.add_parser("var", help="读/写虚拟机变量")
    s.add_argument("action", choices=["get", "set"])
    s.add_argument("name", help="变量名")
    s.add_argument("value", nargs="?", help="set 时的变量值")
    s.add_argument("--scope", default="runtimeConfig",
                   choices=["runtimeConfig", "guestEnv", "guestVar"])
    s.add_argument("--confirm", action="store_true", help="确认写入")
    _add_common(s); s.set_defaults(func=cmd_var)

    s = sub.add_parser("device", help="连接/断开虚拟设备")
    s.add_argument("action", choices=["connect", "disconnect"])
    s.add_argument("name", help="设备名，如 cdrom")
    s.add_argument("--confirm", action="store_true", help="确认操作")
    _add_common(s); s.set_defaults(func=cmd_device)

    s = sub.add_parser("batch", help="批量执行多条命令（一次调用，省往返）")
    s.add_argument("commands", nargs="?", help="多条命令用分号分隔；或每行一条从 stdin 读")
    s.add_argument("--timeout", type=finite_float)
    s.add_argument("--parallel", action="store_true", help="并行提交（默认单脚本顺序执行）")
    s.add_argument("--stop-on-error", action="store_true", dest="stop_on_error")
    _add_common(s); s.set_defaults(func=cmd_batch)

    s = sub.add_parser("http", help="HTTP 备用通道管理")
    s.add_argument("action", choices=["status", "install", "stop", "test"])
    s.add_argument("script", nargs="?", help="test 时执行的脚本（默认探测命令）")
    _add_common(s); s.set_defaults(func=cmd_http)

    s = sub.add_parser("relax", help="调试机取消防护（防火墙/Defender/UAC/IE ESC，可回滚）")
    s.add_argument("--restore", action="store_true", help="按备份还原防护设置")
    _add_common(s); s.set_defaults(func=cmd_relax)

    s = sub.add_parser("setup", help="一键配置新调试机（取消防护+HTTP通道+代理）")
    s.add_argument("--no-relax", action="store_true", dest="no_relax", help="跳过取消防护")
    s.add_argument("--no-http", action="store_true", dest="no_http", help="跳过 HTTP 通道")
    s.add_argument("--no-agent", action="store_true", dest="no_agent", help="跳过代理安装")
    _add_common(s); s.set_defaults(func=cmd_setup)

    s = sub.add_parser("tools", help="让共享 D: 上的调试工具全部可用（映射D盘+修复快捷方式+启动验证）")
    s.add_argument("action", nargs="?", default="setup", choices=["setup", "verify", "list", "unmap"])
    s.add_argument("--tools", default="Program Files", dest="tools", help="共享根下工具目录的相对路径")
    s.add_argument("--launcher", default="调试工具", help="桌面快捷方式文件夹名")
    s.add_argument("--no-map", action="store_true", dest="no_map", help="跳过 D: 盘映射")
    s.add_argument("--no-trust", action="store_true", dest="no_trust", help="跳过 UNC 信任设置")
    s.add_argument("--no-shortcuts", action="store_true", dest="no_shortcuts", help="跳过快捷方式生成")
    s.add_argument("--no-verify", action="store_true", dest="no_verify", help="跳过启动验证")
    _add_common(s); s.set_defaults(func=cmd_tools)

    # ---- 扩展后端（v3.0） ----
    s = sub.add_parser("caps", help="探测 vmcli / vmrest 扩展后端是否可用")
    _add_common(s); s.set_defaults(func=cmd_caps)

    s = sub.add_parser("vmlist", help="列出本机所有虚拟机")
    s.add_argument("--source", default="all", choices=["all", "vmx", "running", "rest"])
    _add_common(s); s.set_defaults(func=cmd_vmlist)

    s = sub.add_parser("vmuse", help="切换目标虚拟机（名称或 vmx 路径，仅本会话）")
    s.add_argument("target", help="VM 名称或 vmx 路径")
    _add_common(s); s.set_defaults(func=cmd_vmuse)

    s = sub.add_parser("hw", help="硬件配置（vmcli）：如 hw chipset query / hw chipset memory --size-mb 8192")
    s.add_argument("group", choices=["chipset", "disk", "nic", "share", "serial",
                                     "sata", "nvme", "vprobes", "config"])
    s.add_argument("action", help="query / cpu / memory / create / extend / present ...")
    s.add_argument("--label", default="", help="设备标签（如 scsi0:0 / ethernet0）")
    s.add_argument("--value", default="", help="要设的值（布尔用 true/false）")
    s.add_argument("--count", type=int, default=0)
    s.add_argument("--size-mb", dest="size_mb", type=int, default=0)
    s.add_argument("--cores", type=int, default=0)
    s.add_argument("--threads", type=int, default=0)
    s.add_argument("--size-gb", dest="size_gb", type=int, default=0)
    s.add_argument("--disk-type", dest="disk_type", type=int, default=0)
    s.add_argument("--filepath", default="")
    s.add_argument("--adapter", default="scsi")
    s.add_argument("--key", default="")
    s.add_argument("--confirm", action="store_true", help="确认写入")
    _add_common(s); s.set_defaults(func=cmd_hw)

    s = sub.add_parser("lifecycle", help="VM 生命周期：clone / create / upgrade（需 --confirm）")
    s.add_argument("action", choices=["clone", "create", "upgrade"])
    s.add_argument("dest", nargs="?", default="", help="clone 的目标 vmx / create 的目标目录")
    s.add_argument("--linked", action="store_true", help="clone 用链接克隆")
    s.add_argument("--snapshot", default="")
    s.add_argument("--name", default="", help="clone 的新名 / create 的 VM 名")
    s.add_argument("--guest-type", dest="guest_type", default="windows9-64")
    s.add_argument("--confirm", action="store_true")
    _add_common(s); s.set_defaults(func=cmd_lifecycle)

    s = sub.add_parser("toolsx", help="VMware Tools（vmcli）：query / install / upgrade")
    s.add_argument("action", choices=["query", "install", "upgrade"])
    s.add_argument("--confirm", action="store_true")
    _add_common(s); s.set_defaults(func=cmd_toolsx)

    s = sub.add_parser("tpl", help="模板：create / deploy（需 --confirm）")
    s.add_argument("action", choices=["create", "deploy"])
    s.add_argument("template", help="模板 .vmtx 路径")
    s.add_argument("--name", default="")
    s.add_argument("--dest", default="")
    s.add_argument("--confirm", action="store_true")
    _add_common(s); s.set_defaults(func=cmd_tpl)

    s = sub.add_parser("mcpbridge", help="把客户机内 127.0.0.1 的 MCP 转发到宿主机：discover/start/status/stop/serve")
    s.add_argument("action", choices=["discover", "start", "status", "stop", "serve", "config"],
                   help="discover=发现 IDA Nexus 动态端口；start=部署并启动客户机 relay；status=探测；stop=停止；serve=宿主机本地转发；config=查看配置")
    s.add_argument("--target-host", dest="target_host", default=None)
    s.add_argument("--target-port", dest="target_port", type=int, default=None)
    s.add_argument("--listen-port", dest="listen_port", type=int, default=None)
    s.add_argument("--local-port", dest="local_port", type=int, default=None)
    s.add_argument("--local-host", dest="local_host", default=None)
    s.add_argument("--guest-host", dest="guest_host", default=None)
    s.add_argument("--bind-ip", dest="bind_ip", default=None)
    s.add_argument("--auto-port", dest="auto_port", action="store_true",
                   help="start/status 时自动发现客户机 IDA Nexus 动态端口（覆盖 target-port）")
    _add_common(s); s.set_defaults(func=cmd_mcpbridge)

    s = sub.add_parser("x64dbg", help="客户机 x64dbg-mcp 桥接：start/status/stop/config（stdio-over-TCP）")
    s.add_argument("action", choices=["start", "status", "stop", "config"],
                   help="start=部署并启动桥接器；status=探测；stop=停止；config=查看配置")
    s.add_argument("--bridge-port", dest="bridge_port", type=int, default=None,
                   help="客户机桥接端口（默认 25132）")
    s.add_argument("--bind-ip", dest="bind_ip", default=None)
    s.add_argument("--python", dest="python", default=None,
                   help="客户机 python.exe 路径")
    s.add_argument("--module", dest="module", default=None)
    s.add_argument("--remote-dir", dest="remote_dir", default=None)
    s.add_argument("--force", dest="force", action="store_true",
                   help="start 时先停掉旧桥接器再启动")
    _add_common(s); s.set_defaults(func=cmd_x64dbg)

    s = sub.add_parser("httpdbg", help="客户机 HTTP Debugger MCP 桥接：setup/start/status/stop/config（stdio-exe-over-TCP）")
    s.add_argument("action", choices=["setup", "start", "status", "stop", "config"],
                   help="setup=绿色版共享盘一键准备并建桥；start=部署并启动桥接器；"
                        "status=探测；stop=停止；config=查看配置")
    s.add_argument("--bridge-port", dest="bridge_port", type=int, default=None,
                   help="客户机桥接端口（默认 25133）")
    s.add_argument("--bind-ip", dest="bind_ip", default=None)
    s.add_argument("--python", dest="python", default=None,
                   help="客户机 python.exe 路径（运行桥接脚本用）")
    s.add_argument("--command", dest="command", default=None,
                   help="客户机 MCP exe 路径（默认 HTTPDebuggerMcp.exe）")
    s.add_argument("--cmd-arg", dest="cmd_arg", action="append", default=None,
                   help="传给 exe 的参数，可重复（带空格的参数整体作为一个值传入）")
    s.add_argument("--remote-dir", dest="remote_dir", default=None)
    s.add_argument("--mode", choices=["bridge", "claude", "codex", "other"],
                   default="bridge",
                   help="config 输出哪种客户端配置：bridge(默认，宿主机 TCP)/claude/codex/other。"
                        "三种 UI 模式只影响配置片段，不改变 MCP 服务本身")
    s.add_argument("--force", dest="force", action="store_true",
                   help="start 时先停掉旧桥接器再启动")
    _add_common(s); s.set_defaults(func=cmd_httpdbg)

    s = sub.add_parser("restx", help="REST 后端（需先启动 vmrest）：如 restx vm list")
    s.add_argument("group", choices=["vm", "power", "nic", "folder", "network", "portforward"])
    s.add_argument("action", help="list / get / create / delete / set / clone / update")
    s.add_argument("--vm-id", dest="vm_id", default="")
    s.add_argument("--name", default="")
    s.add_argument("--state", default="")
    s.add_argument("--nic-type", dest="nic_type", default="nat")
    s.add_argument("--index", type=int, default=0)
    s.add_argument("--cpu", type=int, default=0)
    s.add_argument("--memory", type=int, default=0)
    s.add_argument("--folder-id", dest="folder_id", default="")
    s.add_argument("--host-path", dest="host_path", default="")
    s.add_argument("--vmnet", default="")
    s.add_argument("--protocol", default="tcp")
    s.add_argument("--port", type=int, default=0)
    s.add_argument("--guest-ip", dest="guest_ip", default="")
    s.add_argument("--guest-port", dest="guest_port", type=int, default=0)
    s.add_argument("--confirm", action="store_true")
    _add_common(s); s.set_defaults(func=cmd_restx)

    return p


# MCP 侧已对计数/序号/坐标/超时做非负校验；CLI 走同一套业务函数，
# 不能让 --tail -1 / --hours -1 绕过校验产生负切片等意外行为。
_CLI_NONNEG = (
    "limit", "head", "tail", "hours", "keep", "x", "y", "button", "pid",
    "host_port", "guest_port", "port", "index", "cpu", "memory", "retries",
    "timeout", "delay", "count", "size_mb", "cores", "threads", "size_gb",
    "disk_type",
)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        for key in _CLI_NONNEG:
            val = getattr(args, key, None)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if val < 0:
                    raise VMError(f"参数 {key} 不能为负数（收到 {val}）")
                # 与 MCP 侧一致的上限：delay/timeout 过大会让进程长时间无响应
                # （delay 走 time.sleep，timeout 走 wait 的 deadline）。
                cap = {"timeout": 3600, "delay": 10,
                       "retries": 100, "count": 100000}.get(key)
                if cap is not None and val > cap:
                    raise VMError(f"参数 {key} 不能超过 {cap}（收到 {val}）")
                if key in ("port", "host_port", "guest_port") and val > 65535:
                    raise VMError(f"参数 {key} 不能大于 65535（收到 {val}）")
        cfg = Config.load(args.config)
        # --verbose 只在顶层定义；子命令里重申的 --verbose 走 SUPPRESS 不会覆盖它
        vm = VM(cfg, verbose=getattr(args, "verbose", False))
        with vm:
            return args.func(vm, args)
    except FileNotFoundError as e:
        print(f"找不到配置文件：{e}", file=sys.stderr)
        print("先复制一份 config.json，或显式指定 --config <路径>。", file=sys.stderr)
        return 2
    except VNCUnavailable as e:
        print(f"VNC 不可用：{e}", file=sys.stderr)
        print("检查：虚拟机的 VNC 是否开启、密码是否与 config.json 一致。", file=sys.stderr)
        return 2
    except VMError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    except ValueError as e:
        # REST 端口/协议等校验在共用库里抛 ValueError；CLI 不该刷 traceback。
        print(f"参数错误：{e}", file=sys.stderr)
        return 2
    except OSError as e:
        # 共享盘被占用、文件权限不足等属于可诊断的用户环境问题。
        print(f"系统错误：{e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
