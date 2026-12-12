#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vm_mcp.py — 虚拟机 MCP 服务端（stdio，零第三方依赖）

参照 https://github.com/2501-ai/vmware-mcp 的工具化思路，
但针对【VMware Workstation 本地虚拟机 + 无 guest 凭据】的场景，
底层走 VNC 键鼠 + 共享盘任务投递两条通道。

手工实现 JSON-RPC 2.0 over stdio（MCP 标准传输：一行一条消息），
不依赖 mcp / requests 等包，python3 直接可跑。

接入方式见 README.md「MCP 接入」一节。
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from vmcore import VM, Config, VMError
from vmtunnel import McpTunnel, TunnelError, X64dbgBridge, HttpDebuggerBridge

SERVER_NAME = "vmware-workstation-mcp"
SERVER_VERSION = "3.0.0"
DEFAULT_PROTOCOL = "2024-11-05"
# 本服务实现的是 MCP 2024-11-05 的 tools 子集；未来支持新版本时往这里加。
# initialize 时若客户端请求的版本不在列表里，回退到 DEFAULT_PROTOCOL（MCP 规范要求服务端
# 声明自己支持的版本，而不是无条件回显客户端请求——回显会假装支持其实没实现的协议）。
SUPPORTED_PROTOCOLS = ("2024-11-05", "2024-10-07", "2024-08-01")
MAX_STDIN_LINE = 10 * 1024 * 1024  # 单行请求上限 10MB，防止畸形超大 JSON 吃光内存

# MCP initialize 的 instructions 是规范字段：客户端 AI 在调用任何工具前会先读到它。
# 这是"让工具更好用"的最大杠杆——一次讲清楚工作流，AI 就不用逐一试错 28 个工具。
SERVER_INSTRUCTIONS = """这是一台本地 VMware 虚拟机（Workstation）的控制台。用它执行 PowerShell、传文件、看屏幕、管电源/快照。

【黄金路径】
1. 不确定环境是否正常时，先调 vm_status（快）或 vm_doctor（全链路自检+修复建议）。
2. 在虚拟机里跑命令/脚本：用 vm_run（PowerShell 脚本）或 vm_exec（单行命令）。
   这是【一次调用就返回结果】的——返回文本里已有正文，不要再调 vm_result 去"取结果"。
   只有当你明确要回看历史 job，或 vm_run 输出被截断想看全文时，才用 vm_result(job=...)。
3. 输出被截断：用 vm_result(job=..., tail=2000) 看尾部报错，或 head=2000 看开头。
   截断处会给出 job 名，直接拿来用。
4. 输入中文/长文本：用 vm_paste（剪贴板），不要用 vm_type（只支持 ASCII，逐字符慢且易丢字）。

【传文件】
- 主机 → 虚拟机：vm_put(local_path=主机绝对路径)，返回虚拟机里的路径。
- 虚拟机 → 主机：先在客户机里把文件复制到共享盘，再用 vm_get 取回。
- 需要精确操作客户机文件系统（含凭据）：用 vm_file（action 分派：exists/ls/put/get/rm/mkdir/...）。

【安全约定】
- 删除、覆盖、快照回滚、结束进程、改端口转发等破坏性操作默认只返回【预览】，
  确认无误后再用同样参数加 confirm=true 真正执行。不要省略这一步。

【通道说明】
- 执行通道（direct/agent/http/vnc）自动选择与降级，返回的 mode 字段标明本次走哪条，无需你干预。
- 只有当 vm_run 失败且提示通道问题时，才用 no_direct / direct_only 做诊断。

【VM 生命周期 / 硬件配置（v3.0 新增）】
- 先调 vm_capabilities 确认 vmcli 是否可用；vm_list 列出所有虚拟机，vm_use 切换目标机。
- vm_lifecycle：clone/create/upgrade；vm_hardware：CPU/内存/磁盘/网卡/共享文件夹/串口/SATA/NVMe 等配置。
- vm_tools_ext：Tools 状态/安装/升级；vm_template：模板创建/部署；vm_rest：可选 REST 后端（需先启动 vmrest）。
- 以上写操作默认只预览，确认后传 confirm=true。

【排查】
- 看客户机画面：vm_screenshot（返回 PNG 路径，可用文件预览工具打开）。
- VNC 操作：vm_key / vm_click / vm_type 作用于当前焦点窗口。
- 代理没跑：vm_agent(action="install") 装一次，之后执行脚本免键盘、更稳。
- 出错时看返回文本里的"排查建议"，那里给的是本 MCP 的工具名。"""

# 单次回给 MCP 客户端的正文上限（字符）。日志类命令动辄几十万字符，
# 原样塞进 JSON-RPC 行会让客户端渲染卡死甚至断开；超出部分截断并给出 job 名，
# 需要全文时再调 vm_result 取。
MAX_TEXT = 18000


# --------------------------------------------------------------------------
# 工具定义
# --------------------------------------------------------------------------
TOOLS = [
    {
        "name": "vm_status",
        "description": "查看虚拟机状态：电源、VNC 是否可连、共享目录是否就绪、常驻代理是否在跑。"
                       "执行任何操作前建议先调这个。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "vm_run",
        "description": "在虚拟机内部执行一段 PowerShell 脚本，返回标准输出和退出码。"
                       "这是最常用的工具：一次调用完成执行并取回结果，无需键盘交互（装了代理后）。"
                       "通道自动降级；诊断时可传 no_direct 强制走 agent/vnc，或传 direct_only 只用直连。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "要执行的 PowerShell 代码"},
                "timeout": {"type": "number", "description": "所有通道共享的总超时秒数，默认 120", "default": 120},
                "no_direct": {"type": "boolean", "description": "为 true 时禁用直连，强制走 agent/vnc（诊断用）", "default": False},
                "direct_only": {"type": "boolean", "description": "为 true 时只用直连，失败即报错不降级（诊断直连本身）", "default": False},
            },
            "required": ["script"],
        },
    },
    {
        "name": "vm_exec",
        "description": "在虚拟机内部执行一条命令（vm_run 的简写，适合单行命令）。"
                       "支持 no_direct / direct_only 两个通道诊断开关。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "命令文本，如 dir C:\\ 或 ipconfig"},
                "timeout": {"type": "number", "description": "所有通道共享的总超时秒数，默认 120", "default": 120},
                "no_direct": {"type": "boolean", "description": "为 true 时禁用直连", "default": False},
                "direct_only": {"type": "boolean", "description": "为 true 时只用直连，失败即报错不降级", "default": False},
            },
            "required": ["command"],
        },
    },
    {
        "name": "vm_screenshot",
        "description": "截取虚拟机屏幕，保存为 PNG 并返回路径。用于确认界面状态、排查失败原因。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "保存路径，留空自动命名", "default": ""}},
        },
    },
    {
        "name": "vm_type",
        "description": "向虚拟机当前焦点窗口逐字符输入文字（仅 ASCII，已处理 Shift 符号与大写）。中文请用 vm_paste。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "delay": {"type": "number", "description": "每字符间隔秒数，默认 0.012", "default": 0.012},
            },
            "required": ["text"],
        },
    },
    {
        "name": "vm_paste",
        "description": "通过剪贴板把文字粘贴到虚拟机当前焦点窗口，支持中文和长文本，比逐字符输入更快更稳。",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要粘贴的文本"}},
            "required": ["text"],
        },
    },
    {
        "name": "vm_key",
        "description": "发送组合键，如 win-r、ctrl-a、alt-f4、enter、esc。",
        "inputSchema": {
            "type": "object",
            "properties": {"keys": {"type": "string"}},
            "required": ["keys"],
        },
    },
    {
        "name": "vm_click",
        "description": "在虚拟机屏幕坐标 (x,y) 处点击鼠标左键。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "button": {"type": "integer", "description": "1=左键 3=右键，默认 1", "default": 1},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "vm_power",
        "description": "虚拟机电源操作：start / stop / reset / suspend / status。不需要 guest 凭据。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "stop", "reset", "suspend", "status"]}
            },
            "required": ["action"],
        },
    },
    {
        "name": "vm_agent",
        "description": "管理客户机常驻代理。install 只需做一次，之后 vm_run/vm_exec 完全免键盘、更稳定。"
                       "stop 停止代理；autostart/noautostart 注册/取消开机自启（虚拟机重启后代理自动恢复）；"
                       "autostart-status 查询自启状态；status 查询代理心跳。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["install", "stop", "status",
                                                      "autostart", "noautostart", "autostart-status"]}
            },
            "required": ["action"],
        },
    },
    {
        "name": "vm_doctor",
        "description": "一键自检整条虚拟机链路：配置、电源、VNC、共享盘、代理、命令执行，"
                       "并给出修复建议。调试前建议先调这个确认环境健康。",
        "inputSchema": {
            "type": "object",
            "properties": {"fix": {"type": "boolean", "description": "为 true 时自动尝试修复代理", "default": False}},
        },
    },
    {
        "name": "vm_put",
        "description": "把主机上的文件复制进共享目录，虚拟机内可直接用 guest 路径读取。返回客户机路径。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "local_path": {"type": "string", "description": "主机文件绝对路径"},
                "name": {"type": "string", "description": "在共享目录里的文件名，留空沿用原名", "default": ""},
            },
            "required": ["local_path"],
        },
    },
    {
        "name": "vm_get",
        "description": "把共享目录里虚拟机生成的文件取回主机（如日志、截图、诊断产物）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "主机侧共享目录里的文件路径"},
                "out": {"type": "string", "description": "主机上保存路径，留空存到 recv/ 目录", "default": ""},
            },
            "required": ["path"],
        },
    },
    {
        "name": "vm_history",
        "description": "查看最近在虚拟机里执行过的任务记录（时间/job名/退出码/输出摘要），用于回看历史调试结果。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "显示条数，默认 10", "default": 10},
            },
        },
    },
    {
        "name": "vm_result",
        "description": "回看某个 job 的输出（vm_run/vm_exec 返回的 job 名，支持前缀）。"
                       "默认走与 vm_run 相同的截断保护，避免超长日志撑爆客户端；"
                       "只看报错/尾部时传 tail 字符数，只看开头传 head。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job": {"type": "string", "description": "job 名或前缀"},
                "head": {"type": "integer", "description": "只取前 N 个字符（与 tail 可同时给）", "default": 0},
                "tail": {"type": "integer", "description": "只取后 N 个字符，日志排查最常用", "default": 0},
            },
            "required": ["job"],
        },
    },
    {
        "name": "vm_clean",
        "description": "清理 out/ 里过期的任务结果文件，释放共享盘空间。只清超过保留期且不在最近 N 个内的 .done/.txt，不碰 in/ 和 run/。真正删除前需先预览再传 confirm=true；dry_run 只列出不删除。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hours": {"type": "number", "description": "清理多少小时前的，默认 24", "default": 24},
                "keep": {"type": "integer", "description": "保留最近 N 个任务，默认 20", "default": 20},
                "dry_run": {"type": "boolean", "description": "只列出不删除", "default": False},
                "confirm": {"type": "boolean", "description": "真正删除需传 true；不传只返回预览", "default": False},
            },
        },
    },
    # ---- 快照管理 ----
    {
        "name": "vm_snapshot",
        "description": "快照管理：list 列出/create 创建/revert 回滚/delete 删除。revert 和 delete 是破坏性操作，先不传 confirm 预览，确认后再传 confirm=true 执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "create", "revert", "delete"]},
                "name": {"type": "string", "description": "快照名（create/revert/delete 必填）", "default": ""},
                "confirm": {"type": "boolean", "description": "破坏性操作需传 true 才真正执行", "default": False},
                "and_children": {"type": "boolean", "description": "delete 时连同子快照一起删", "default": False},
            },
            "required": ["action"],
        },
    },
    {
        "name": "vm_pause",
        "description": "暂停或继续虚拟机（pause/unpause）。",
        "inputSchema": {
            "type": "object",
            "properties": {"resume": {"type": "boolean", "description": "true=继续，false/省略=暂停", "default": False}},
        },
    },
    # ---- 客户机文件 / 目录 ----
    {
        "name": "vm_file",
        "description": "客户机文件/目录操作（走 vmrun guest 凭据，不经共享盘）：exists / dir_exists / ls / put(主机→客机) / get(客机→主机) / rm / mkdir / rmdir / rename。删除、覆盖、创建类操作需 confirm=true 才执行，否则只返回预览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["exists", "dir_exists", "ls", "put", "get",
                                                      "rm", "mkdir", "rmdir", "rename"]},
                "path": {"type": "string", "description": "客户机路径；put 时另用 local_path 指定主机源文件；get 时用 local_path 指定主机保存位置"},
                "local_path": {"type": "string", "description": "主机侧路径（put 的源 / get 的目标）", "default": ""},
                "new_path": {"type": "string", "description": "rename 的新路径", "default": ""},
                "confirm": {"type": "boolean", "description": "破坏性操作需传 true 才执行", "default": False},
            },
            "required": ["action", "path"],
        },
    },
    # ---- 进程 ----
    {
        "name": "vm_process",
        "description": "列出客户机进程（list）或结束进程（kill，破坏性，需 confirm=true）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "kill"]},
                "pid": {"type": "integer", "description": "kill 时的进程 PID", "default": 0},
                "confirm": {"type": "boolean", "description": "kill 需传 true 才执行", "default": False},
            },
            "required": ["action"],
        },
    },
    # ---- 网络 / Tools / 端口转发 ----
    {
        "name": "vm_net",
        "description": "网络与 Tools：ip 取客户机IP(wait=true 可等待) / host_networks 列主机虚拟网络 / tools 查 VMware Tools 状态 / pf_list 列端口转发 / pf_set 添加端口转发 / pf_del 删除端口转发(需 confirm)。mcp_tunnel_* 转发客户机内 TCP 型 MCP（如 IDA Nexus）；x64dbg_bridge_* 为客户机 x64dbg-mcp 建 stdio→TCP 桥（默认 25132，宿主机直连）；httpdbg_bridge_* 为客户机 HTTP Debugger MCP（exe 型 stdio）建桥（默认 25133），setup 可一键完成绿色版共享盘的 MCP 开关/服务/UI 准备并建桥。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["ip", "host_networks", "tools",
                                                      "pf_list", "pf_set", "pf_del",
                                                      "mcp_tunnel_status", "mcp_tunnel_start",
                                                      "mcp_tunnel_stop",
                                                      "x64dbg_bridge_status", "x64dbg_bridge_start",
                                                      "x64dbg_bridge_stop",
                                                      "httpdbg_bridge_status", "httpdbg_bridge_start",
                                                      "httpdbg_bridge_stop", "httpdbg_bridge_setup"]},
                "wait": {"type": "boolean", "description": "ip 时是否等待客户机拿到 IP", "default": False},
                "network": {"type": "string", "description": "虚拟网络名，如 vmnet8（pf_* 用）", "default": ""},
                "protocol": {"type": "string", "description": "tcp/udp，默认 tcp", "default": "tcp"},
                "host_port": {"type": "integer", "description": "主机端口", "default": 0},
                "guest_ip": {"type": "string", "description": "客户机 IP", "default": ""},
                "guest_port": {"type": "integer", "description": "客户机端口", "default": 0},
                "description": {"type": "string", "default": ""},
                "target_port": {"type": "integer", "description": "mcp_tunnel：客户机内 MCP 端口（默认 2513，IDA Nexus）", "default": 0},
                "listen_port": {"type": "integer", "description": "mcp_tunnel：客户机 relay 监听端口（默认 25131）", "default": 0},
                "bridge_port": {"type": "integer", "description": "x64dbg_bridge：客户机 stdio→TCP 桥接端口（默认 25132，宿主机直连）；httpdbg_bridge 默认 25133", "default": 0},
                "command": {"type": "string", "description": "httpdbg_bridge：客户机 MCP exe 路径（默认 HTTPDebuggerMcp.exe）", "default": ""},
                "confirm": {"type": "boolean", "description": "pf_set/pf_del 需传 true 才执行", "default": False},
            },
            "required": ["action"],
        },
    },
    # ---- 变量 / 设备 ----
    {
        "name": "vm_variable",
        "description": "读/写虚拟机变量（vmrun readVariable/writeVariable）。写操作需 confirm=true。scope 可取 runtimeConfig/guestEnv/guestVar。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set"]},
                "name": {"type": "string"},
                "value": {"type": "string", "description": "set 时的值", "default": ""},
                "scope": {"type": "string", "default": "runtimeConfig"},
                "confirm": {"type": "boolean", "description": "set 需传 true 才执行", "default": False},
            },
            "required": ["action", "name"],
        },
    },
    {
        "name": "vm_device",
        "description": "连接/断开虚拟设备（如 cdrom）。破坏性操作需 confirm=true。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["connect", "disconnect"]},
                "name": {"type": "string", "description": "设备名，如 cdrom"},
                "confirm": {"type": "boolean", "default": False},
            },
            "required": ["action", "name"],
        },
    },
    # ---- 批量执行 ----
    {
        "name": "vm_batch",
        "description": "一次调用执行多条 PowerShell 命令，显著减少往返。默认把所有命令拼成一段脚本一次执行（最快，约等于单条命令耗时）；parallel=true 则并行提交。适合需要连续跑多条诊断命令的场景。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "commands": {"type": "array", "items": {"type": "string"},
                             "description": "命令数组，如 ['hostname','whoami']"},
                "timeout": {"type": "number", "description": "总超时秒数", "default": 120},
                "parallel": {"type": "boolean", "description": "是否并行提交，默认顺序单脚本", "default": False},
                "stop_on_error": {"type": "boolean",
                                  "description": "顺序模式下首个命令失败即中止；不能与 parallel=true 同时使用",
                                  "default": False},
            },
            "required": ["commands"],
        },
    },
    # ---- HTTP 备用通道 & 调试机一键配置 ----
    {
        "name": "vm_http",
        "description": "HTTP 备用通道管理：status 探活/install 部署常驻服务(8080+开机自启)/stop 停止/test 发一条命令测试。当 direct/agent/VNC 卡死时，run() 会自动降级走 http。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "install", "stop", "test"],
                           "description": "操作类型"},
                "script": {"type": "string", "description": "test 时执行的 PowerShell 脚本", "default": ""},
            },
            "required": ["action"],
        },
    },
    {
        "name": "vm_relax_security",
        "description": "调试机取消防护（Windows 防火墙/Defender/SmartScreen/UAC/IE ESC）。restore=true 按备份还原。仅用于隔离的调试虚拟机。部分设置需重启客户机生效。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "restore": {"type": "boolean", "description": "true=按备份还原防护，默认 false=关闭", "default": False},
            },
        },
    },
    {
        "name": "vm_setup_debug",
        "description": "一键把新虚拟机配置成调试友好状态：关闭防护 + 部署 HTTP 备用通道 + 装常驻代理。幂等可重复执行，全部走 direct 通道。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "no_relax": {"type": "boolean", "description": "跳过取消防护", "default": False},
                "no_http": {"type": "boolean", "description": "跳过 HTTP 通道", "default": False},
                "no_agent": {"type": "boolean", "description": "跳过代理安装", "default": False},
            },
        },
    },
    # ---- 扩展后端：VM 生命周期 / 硬件配置 / Tools / 模板 / REST（v3.0.0） ----
    {
        "name": "vm_capabilities",
        "description": "探测扩展后端能力：vmcli.exe 路径与可用性、vmrest REST 服务是否可达。用新工具前先调这个确认环境。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "vm_list",
        "description": "列出本机所有虚拟机（扫描常见目录 + vmrun 运行中 + 可选 REST），返回名称/vmx路径/是否运行中。配合 vm_use 切换目标机。source: all(默认)/vmx/running/rest。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": ["all", "vmx", "running", "rest"],
                           "description": "来源，默认 all", "default": "all"},
            },
        },
    },
    {
        "name": "vm_use",
        "description": "切换后续工具操作的目标虚拟机：传名称（模糊匹配）或完整 .vmx 路径。只影响本次会话，不改 config.json。",
        "inputSchema": {
            "type": "object",
            "properties": {"target": {"type": "string", "description": "VM 名称或 vmx 路径"}},
            "required": ["target"],
        },
    },
    {
        "name": "vm_lifecycle",
        "description": "VM 生命周期：clone 克隆当前机到 dest_path（clone_type=full/linked，可指定快照）/ create 新建 VM / upgrade 升级硬件格式。均为破坏性操作，先不加 confirm 预览，确认后传 confirm=true 执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["clone", "create", "upgrade"]},
                "dest_path": {"type": "string", "description": "clone 的目标 vmx 路径", "default": ""},
                "clone_type": {"type": "string", "enum": ["full", "linked"], "default": "full"},
                "snapshot": {"type": "string", "description": "clone 的源快照名", "default": ""},
                "clone_name": {"type": "string", "description": "clone 的新机名", "default": ""},
                "name": {"type": "string", "description": "create 的 VM 名", "default": ""},
                "dir_path": {"type": "string", "description": "create 的目标目录", "default": ""},
                "guest_type": {"type": "string", "description": "create 的客户机类型，默认 windows9-64", "default": "windows9-64"},
                "confirm": {"type": "boolean", "description": "破坏性操作需传 true 才执行", "default": False},
            },
            "required": ["action"],
        },
    },
    {
        "name": "vm_hardware",
        "description": "硬件配置（vmcli，实测校准）：group/action 分派。chipset: query/cpu(count)/memory(size_mb)/cores/threads；disk: query/create(filepath,size_gb)/extend(label,size_gb)/purge(label)；nic: query/connect(label,value)/network/present/connected/device/purge；share(HGFS): query/enabled/path/name/read/write/present；serial/sata/nvme: query/present(label,value)/purge；vprobes: query/enabled/load/reset；config: query/set(key,value)。写操作需 confirm=true。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "string", "enum": ["chipset", "disk", "nic", "share", "serial",
                                                     "sata", "nvme", "vprobes", "config"]},
                "action": {"type": "string", "description": "见描述中的各组动作"},
                "label": {"type": "string", "description": "设备标签，如 scsi0:0 / ethernet0 / vmnet 共享名", "default": ""},
                "value": {"type": "string", "description": "要设置的值（布尔或字符串）", "default": ""},
                "count": {"type": "integer", "description": "CPU 数", "default": 0},
                "size_mb": {"type": "integer", "description": "内存 MB", "default": 0},
                "cores": {"type": "integer", "description": "每插槽核心数", "default": 0},
                "threads": {"type": "integer", "description": "每核线程数", "default": 0},
                "size_gb": {"type": "integer", "description": "磁盘容量 GB", "default": 0},
                "filepath": {"type": "string", "description": "新建磁盘的 vmdk 路径", "default": ""},
                "disk_type": {"type": "integer", "description": "磁盘类型整数（vmcli -t）", "default": 0},
                "adapter": {"type": "string", "description": "适配器类型，默认 scsi", "default": "scsi"},
                "key": {"type": "string", "description": "config 参数名", "default": ""},
                "confirm": {"type": "boolean", "description": "写操作需传 true 才执行", "default": False},
            },
            "required": ["group", "action"],
        },
    },
    {
        "name": "vm_tools_ext",
        "description": "VMware Tools 管理（vmcli）：query 查询状态 / install 安装 / upgrade 升级。query 只读，install/upgrade 需 confirm=true。注意与老的 vm_net(action='tools') 区别：那个走 vmrun checkToolsState，这个走 vmcli 更完整。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["query", "install", "upgrade"]},
                "confirm": {"type": "boolean", "default": False},
            },
            "required": ["action"],
        },
    },
    {
        "name": "vm_template",
        "description": "虚拟机模板：create 从当前 VM 建模板 / deploy 从模板部署新 VM。破坏性操作需 confirm=true。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "deploy"]},
                "template_path": {"type": "string", "description": "模板 .vmtx 路径"},
                "name": {"type": "string", "description": "create 时的模板名", "default": ""},
                "dest_path": {"type": "string", "description": "deploy 的目标目录", "default": ""},
                "confirm": {"type": "boolean", "default": False},
            },
            "required": ["action", "template_path"],
        },
    },
    {
        "name": "vm_rest",
        "description": "可选 REST 后端（需先启动 vmrest 并配置凭据）：vm list/get/clone/delete/update / power get/set / nic list/create/delete / folder list/create/delete / network list / portforward list/set/delete。服务不可用时返回明确启动提示。破坏性操作需 confirm=true。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "string", "enum": ["vm", "power", "nic", "folder", "network", "portforward"]},
                "action": {"type": "string", "description": "见描述中的各组动作"},
                "vm_id": {"type": "string", "description": "REST 的 VM ID", "default": ""},
                "name": {"type": "string", "default": ""},
                "state": {"type": "string", "description": "power set 的状态：on/off/shutdown/suspend/pause/unpause", "default": ""},
                "type": {"type": "string", "description": "nic create 的类型", "default": "nat"},
                "index": {"type": "integer", "description": "nic delete 的序号", "default": 0},
                "cpu": {"type": "integer", "description": "vm update 的 CPU 数", "default": 0},
                "memory_mb": {"type": "integer", "description": "vm update 的内存 MB", "default": 0},
                "folder_id": {"type": "string", "default": ""},
                "host_path": {"type": "string", "default": ""},
                "vmnet": {"type": "string", "description": "虚拟网络名，如 vmnet8", "default": ""},
                "protocol": {"type": "string", "default": "tcp"},
                "port": {"type": "integer", "default": 0},
                "guest_ip": {"type": "string", "default": ""},
                "guest_port": {"type": "integer", "default": 0},
                "confirm": {"type": "boolean", "default": False},
            },
            "required": ["group", "action"],
        },
    },
    {
        "name": "vm_setup_tools",
        "description": "让共享主机 D: 上的调试工具(Z:\\D\\Program Files)在客户机里全部可用：持久映射 D: 盘+登录自映射、信任 UNC、去 MOTW、桌面生成'调试工具'快捷方式、修复旧 Z: 快捷方式、逐个启动验证。action=setup/verify/list/unmap；unmap 只解除映射不删工具。新虚拟机一键启用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["setup", "verify", "list", "unmap"],
                           "description": "setup(默认)=完整配置并验证；verify=只启动验证；list=只列工具；unmap=撤销 D: 映射", "default": "setup"},
                "tools_relative": {"type": "string", "description": "共享根下工具目录相对路径，默认 'Program Files'", "default": "Program Files"},
                "launcher_name": {"type": "string", "description": "桌面快捷方式文件夹名，默认 '调试工具'", "default": "调试工具"},
                "no_map": {"type": "boolean", "description": "跳过 D: 盘映射", "default": False},
                "no_trust": {"type": "boolean", "description": "跳过 UNC 信任设置", "default": False},
                "no_shortcuts": {"type": "boolean", "description": "跳过快捷方式生成/修复", "default": False},
                "no_verify": {"type": "boolean", "description": "跳过启动验证（更快）", "default": False},
            },
        },
    },
]


# --------------------------------------------------------------------------
# 工具实现
# --------------------------------------------------------------------------
# 已经由 _clip 截断过的文本不再二次截断，否则会叠加两个"中间省略"提示、
# 把可读的头尾重新切碎。这里必须在调用点显式声明，不能靠正文里有没有
# "中间省略"来猜：客户机脚本输出这几个字就能让任意长的响应绕过 mcp_max_text。
# REST / HTTP 读取器自己的"响应体已截断"只代表 4MB/8MB 上限，远大于 MCP 预算，
# 仍由各调用点决定是否需要在 _text 里继续收敛。


def _text(s: str, is_error: bool = False, preclipped: bool = False) -> dict:
    if not isinstance(s, str):
        s = str(s)
    if not preclipped:
        s = _clip(s)
    return {"content": [{"type": "text", "text": s}], "isError": is_error}


def _is_error(r) -> bool:
    """统一判断工具结果的 isError：确认预览不是执行失败。

    破坏性操作的"预览"（未传 confirm）由 core 闸门返回 {ok:False, preview:True}。
    它表示"等待用户确认"的正常交互，不应标成 isError —— 否则 AI 客户端会把
    需要确认当成调用失败并可能放弃操作。此前 MCP 层提前拦截的分支用
    `_text(..., False)`，而闸门下沉的分支用 `not r.get('ok')`（=True），
    同类预览给出相反的信号。集中到这里保证全部一致。
    """
    if not isinstance(r, dict):
        return True
    if r.get("preview"):
        return False
    return not r.get("ok", False)


def _safe_cut(s: str) -> str:
    """截断点落在 JSON 转义序列中间时回退，避免留下残缺的 \\ / \\" 转义。"""
    i = len(s) - 1
    while i >= 0 and s[i] == "\\":
        i -= 1
    # 尾部反斜杠为奇数个，说明最后一个是转义起始符（如 \" 被截成一半）
    if (len(s) - 1 - i) % 2 == 1:
        return s[:-1]
    return s


def _clip(text: str, job: str | None = None) -> str:
    """限制单条返回的正文长度：留头 + 留尾，中间省略，并给出取全文的正确方法。"""
    # 孤立 surrogate（来自客户机 UTF-16 日志）会让 json.dumps 失败；
    # 先替换掉，避免一条坏日志拖垮整个响应序列化。
    if any(0xD800 <= ord(c) <= 0xDFFF for c in text):
        text = text.encode("utf-8", "replace").decode("utf-8", "replace")
    limit = max(200, MAX_TEXT)  # 防御：直接改模块变量或非法配置时也不能切出负片段
    if len(text) <= limit:
        return text
    head_n = int(limit * 0.7)
    tail_n = int(limit * 0.2)
    head = _safe_cut(text[:head_n])
    # 用 len(head) 而非 head_n：_safe_cut 可能回退一个转义符，计数要跟实际保留量一致
    omitted = len(text) - len(head) - tail_n
    hint = f"\n\n...（中间省略 {omitted} 字符，原文共 {len(text)} 字符）..."
    if job:
        # vm_result 自己也有同样的上限，不能再误导说"调它取全文"——要看报错用 tail，
        # 要看开头用 head；真要完整文本得在主机侧走 CLI（CLI 不受 MCP 上限约束）。
        hint += (f"\n看尾部报错：vm_result(job='{job}', tail=2000)；"
                 f"看开头：vm_result(job='{job}', head=2000)；"
                 f"完整原文：主机侧 CLI `vmctl.py result {job}`")
    return head + hint + "\n" + text[-tail_n:]


def _fmt(r: dict) -> str:
    """统一的执行结果抬头 + 正文（带截断保护）。"""
    # r.ps1 会在正文首尾加 === job: / === exit: 标记行，纯噪音：job 已经在抬头里了
    body = _MARKER_RE.sub("", r["output"]).strip() or "(无输出)"
    body = _clip(body, r.get("job"))
    head = (f"ok={r['ok']} exit={r['exit_code']} mode={r['mode']} "
            f"elapsed={r['elapsed']}s")
    if r.get("job"):
        head += f" job={r['job']}"
    return f"{head}\n\n{body}"


_MARKER_RE = re.compile(r"(?m)^=== (job|exit):.*(?:\n|$)")


# 从工具定义里取必填参数，统一在分发前校验：
# 旧实现直接 args["x"]，缺参数会抛 KeyError，用户看到的是堆栈而不是"少传了什么"。
_REQUIRED = {t["name"]: t["inputSchema"].get("required", []) for t in TOOLS}
# 合法参数名集合：用于拦截拼错的参数名（v2.8.0）。
_SCHEMA_PROPS = {
    t["name"]: set(t["inputSchema"].get("properties", {})) for t in TOOLS
}
_SCHEMA_TYPES = {
    t["name"]: {k: v.get("type") for k, v in t["inputSchema"].get("properties", {}).items()
                if v.get("type")}
    for t in TOOLS
}
# enum 也做前置校验：action 传错值时，直接列出合法值，而不是走到"未知 xx 操作"再报笼统错。
_SCHEMA_ENUMS = {
    t["name"]: {k: v["enum"] for k, v in t["inputSchema"].get("properties", {}).items()
                if v.get("enum")}
    for t in TOOLS
}

# JSON 里的 bool 是 int 的子类，校验整数时必须排除 True/False，否则 vm_click(x=true) 会被当 1。
_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}
_TYPE_LABEL = {"string": "字符串", "integer": "整数", "number": "数字",
               "boolean": "布尔值 true/false", "array": "数组", "object": "对象"}

# 计数/序号/坐标/超时类参数不接受负数。Python 负切片语义会让 limit=-1 变成
# "除最后一个外的全部"（曾真实返回 380 条）、head/tail 负数会切出意外片段，
# 端口/序号负数则会拼出非法命令。统一在这里拦下，给出明确提示。
_NONNEG_KEYS = {
    "limit", "head", "tail", "index", "port", "host_port", "guest_port",
    "pid", "count", "size_mb", "size_gb", "cores", "threads", "x", "y",
    "button", "cpu", "memory_mb", "timeout", "delay", "hours", "keep",
    "disk_type",
}

# 数值上限：没有上限时，delay=1e9 会让 time.sleep 卡住 MCP 进程到永久，
# timeout=1e9 会让 wait 的 deadline 永不到达。二者都是用户/AI 可传入的参数，
# 必须设一个宽松但实际的上限。timeout 3600s（1 小时）足够任何合法长操作；
# delay 10s/字符已极端超出正常输入速度。
_MAX_KEYS = {"timeout": 3600, "delay": 10}

# 这些参数运行时要求严格正数（_safe_timeout 要求 >0）：0 不算负数会通过
# apply_config_defaults 的非负检查，却被注入 schema default 后在 run() 里
# 变成"总预算 0、立即超时"的混乱行为。delay=0 是合法的（无延迟），不在此列。
_POSITIVE_KEYS = {"timeout"}

# 配置里的 mcp_max_text 是"允许返回多少文本"的总闸门。过大（例如手滑写成
# 10**12）虽不会立刻崩，但一次日志就能让 stdio 写出 GB 级响应把客户端拖死。
# 200 万字符已远超正常排查需要；再大请用 CLI 直接看文件。
_MAX_CONFIG_TEXT = 2_000_000


def _is_finite_number(value) -> bool:
    """判断数值是否有限；整数任意大都是有限的，不能先转 float（会 OverflowError）。"""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False

# 端口上限：0 是"未提供"哨兵（由下游按需校验），但 >65535 一定非法，
# 早拦住可避免拼接出无效 REST URL / vmrun 参数。
_PORT_KEYS = {"port", "host_port", "guest_port"}


def _build_defaults() -> dict:
    """从 TOOLS 抽取 {工具: {可选参数: default}}，作为运行时注入的单一真相源。"""
    return {
        t["name"]: {k: v["default"] for k, v in t["inputSchema"].get("properties", {}).items()
                    if "default" in v and k not in t["inputSchema"].get("required", [])}
        for t in TOOLS
    }


# config.json 的可调参数 → 要同步的 (工具, 参数)。
# 目的：让 tools/list 里 AI 看到的 default 就是运行时真正生效的值，二者永不脱节。
# 新增"可由配置调节"的 MCP 参数时，只需在这里加一条映射。
_CONFIG_DEFAULTS = {
    "default_timeout": [("vm_run", "timeout"), ("vm_exec", "timeout"), ("vm_batch", "timeout")],
    "type_delay": [("vm_type", "delay")],
    # launch_retries / agent_heartbeat_seconds 目前不通过 MCP 参数暴露，留在 CLI/内部使用。
}


def _short_repr(value, limit: int = 80) -> str:
    """配置值的简短表示：手滑写成 10**400 这类超长数字时，启动日志不该刷几 KB。"""
    s = repr(value)
    return s if len(s) <= limit else s[:limit] + f"...(共 {len(s)} 字符)"


def apply_config_defaults(cfg) -> None:
    """用 config.json 的值改写 schema default 并重建注入索引。main() 启动时调用一次。

    这样既保住配置优先级（改 config.json 即生效），又让 AI 通过 tools/list 看到真实默认值，
    还消除了"schema 声明一套、代码靠下游兜底另一套"的双重维护。
    """
    global _DEFAULTS, MAX_TEXT
    for key, targets in _CONFIG_DEFAULTS.items():
        if key not in cfg:
            continue
        val = cfg[key]
        for tool, param in targets:
            t = next((x for x in TOOLS if x["name"] == tool), None)
            spec = t["inputSchema"].get("properties", {}).get(param) if t else None
            if not spec:
                continue
            # 配置值要写进 tools/list 暴露给 AI，必须和运行时校验一致：
            # 曾实测 default_timeout=-5 / type_delay='fast' 被原样注入，AI 没传参
            # 却收到"参数需要数字/不能为负"。非法值只提示、不污染 schema。
            want = spec.get("type")
            check = _TYPE_CHECKS.get(want)
            reasons = []
            if check and not check(val):
                reasons.append(f"需要{_TYPE_LABEL.get(want, want)}，实际 {type(val).__name__}")
            if (want in ("integer", "number") and isinstance(val, (int, float))
                    and not isinstance(val, bool)):
                # 超大整数（如 10**400）转 float 会 OverflowError；整数本身是有限值，
                # 直接放行给下面的 _MAX_KEYS 上限判断即可，不能在这里崩掉启动流程。
                if not _is_finite_number(val):
                    reasons.append("必须是有限数值")
            if (param in _NONNEG_KEYS and isinstance(val, (int, float))
                    and not isinstance(val, bool) and val < 0):
                reasons.append("不能为负数")
            if (param in _POSITIVE_KEYS and isinstance(val, (int, float))
                    and not isinstance(val, bool) and val <= 0):
                reasons.append("必须大于 0")
            if (param in _MAX_KEYS and isinstance(val, (int, float))
                    and not isinstance(val, bool) and val > _MAX_KEYS[param]):
                reasons.append(f"不能超过 {_MAX_KEYS[param]}")
            if reasons:
                print(f"[vm_mcp] 配置项 {key}={_short_repr(val)} 对 {tool}/{param} 无效"
                      f"（{'、'.join(reasons)}），保留默认值 {_short_repr(spec.get('default'))}",
                      file=sys.stderr)
                continue
            spec["default"] = val
    # 截断上限也可由配置调节（日志场景可调大），所有引用 MAX_TEXT 的地方自动生效。
    # 必须设下限：负数会让 _clip 的 head_n/tail_n 为负，切出畸形正文和错误的省略计数。
    if "mcp_max_text" in cfg:
        try:
            raw = cfg["mcp_max_text"]
            if raw is None:
                raise ValueError("不能为 null")
            # int(inf) 抛 OverflowError（不在 TypeError/ValueError 之列），
            # 会让 MCP 服务端启动刷栈崩溃；先校验有限性（大整数本身合法）。
            if not _is_finite_number(raw):
                raise ValueError("必须是有限数值")
            want = int(raw)
        except (TypeError, ValueError, OverflowError):
            want = 18000
        if want > _MAX_CONFIG_TEXT:
            print(f"[vm_mcp] 配置项 mcp_max_text={_short_repr(want)} 超过上限 "
                  f"{_MAX_CONFIG_TEXT}，已收敛到上限；需要完整原文请用 CLI",
                  file=sys.stderr)
            want = _MAX_CONFIG_TEXT
        MAX_TEXT = max(200, want)  # 太小连提示都放不下，200 是可用下限
    _DEFAULTS = _build_defaults()


# 模块级兜底：单测直接 import 而不走 main() 时，用 TOOLS 里的静态 default。
_DEFAULTS = _build_defaults()


def call_tool(vm: VM, name: str, args: dict) -> dict:
    # 默认值注入和数值字符串转换会改写 args；调用方（批量测试/其他工具）常常
    # 复用同一个 dict，原地改写会让下一次调用继承上一次的隐式参数。
    if not isinstance(args, dict):
        return _text("arguments 必须是对象", True)
    args = dict(args)
    try:
        # name 必须是字符串：传 list/dict 会让 _REQUIRED.get(name) 抛
        # "unhashable type" 并把 traceback 泄漏给客户端（曾真实复现）。
        if not isinstance(name, str) or not name.strip():
            return _text("工具名 name 必须是非空字符串", True)
        missing = [k for k in _REQUIRED.get(name, [])
                   if k not in args or args[k] is None or args[k] == ""]
        if missing:
            return _text(f"{name} 缺少必填参数：{', '.join(missing)}", True)

        # 未知参数前置校验（v2.8.0）：拼错的参数名不再被静默忽略——
        # 否则 AI 以为 confirm / no_direct 等选项生效了，实际走的还是默认值。
        allowed = _SCHEMA_PROPS.get(name, set())
        unknown = [k for k in args if k not in allowed and not k.startswith("_")]
        if unknown:
            parts = []
            for k in unknown:
                guess = difflib.get_close_matches(k, sorted(allowed), n=1, cutoff=0.6)
                sug = f"（是不是想传 '{guess[0]}'？）" if guess else ""
                parts.append(f"'{k}'{sug}")
            return _text(f"{name} 不认识参数：{', '.join(parts)}；"
                         f"本工具可用参数：{', '.join(sorted(allowed))}", True)

        # 注入 schema default（已被 config 值改写）：让下游所有 args.get 直接拿到生效值，
        # 不再依赖各函数内部兜底；只填缺失键，显式传入的 "" / 0 / False 都是用户意图，不覆盖。
        for key, val in _DEFAULTS.get(name, {}).items():
            if key not in args or args[key] is None:
                args[key] = val

        # 类型校验前置：x='abc' 直接给友好提示，不再让用户看到 int() 的堆栈（坑 16）。
        # 纯数字字符串自动转数值（v2.8.0）：AI 偶尔把 timeout 写成 "120"，
        # 与其报错让它再改一轮，不如安静地按数字用；非数字仍按下面的友好报错处理。
        for key, want in _SCHEMA_TYPES.get(name, {}).items():
            if key not in args or args[key] is None:
                continue
            raw = args[key]
            if want in ("integer", "number") and isinstance(raw, str):
                s = raw.strip()
                # 超长数字字符串：Python 3.11+ 对 int() 有 4300 位限制，
                # 直接转换会抛 ValueError 被当成"意外异常"回一屏堆栈。
                if len(s) > 64:
                    return _text(f"{name} 参数 {key} 数字字符串过长", True)
                # 用显式 [0-9] 而非 \d：Python 的 \d 匹配全角/阿拉伯/天城文数字，
                # 会让 '１２３' 被静默转成 123，与 '+123'（拒绝）不一致。
                # 只接受 ASCII 十进制，避免非预期输入被当成正确值。
                if re.fullmatch(r"-?[0-9]+", s):
                    args[key] = int(s)
                elif want == "number" and re.fullmatch(r"-?[0-9]+\.[0-9]+", s):
                    args[key] = float(s)
            check = _TYPE_CHECKS.get(want)
            if check and not check(args[key]):
                got = type(args[key]).__name__
                return _text(f"{name} 参数 {key} 需要{_TYPE_LABEL.get(want, want)}，"
                             f"实际收到 {got}（值：{raw!r}）", True)
            # Python 的 json.loads 默认接受 NaN/Infinity（非标准 JSON）；
            # 直接调用 call_tool 时也可能传入 float('nan')。这些值会让
            # time.sleep(nan) 抛栈、timeout=NaN 让等待预算失效，必须先挡住。
            if want in ("integer", "number") and isinstance(args[key], float) \
                    and not math.isfinite(args[key]):
                return _text(f"{name} 参数 {key} 必须是有限数值"
                             f"（收到 {args[key]!r}）；NaN/Infinity 不是合法数值", True)
            if (key in _NONNEG_KEYS
                    and isinstance(args[key], (int, float))
                    and not isinstance(args[key], bool) and args[key] < 0):
                return _text(f"{name} 参数 {key} 不能为负数（收到 {args[key]}）", True)
            if (key in _POSITIVE_KEYS
                    and isinstance(args[key], (int, float))
                    and not isinstance(args[key], bool) and args[key] <= 0):
                return _text(f"{name} 参数 {key} 必须大于 0（收到 {args[key]}）", True)
            if (key in _MAX_KEYS and isinstance(args[key], (int, float))
                    and not isinstance(args[key], bool) and args[key] > _MAX_KEYS[key]):
                return _text(f"{name} 参数 {key} 不能超过 {_MAX_KEYS[key]}（收到 {args[key]}）；"
                             f"过大会让进程长时间无响应", True)
            if key in _PORT_KEYS and args[key] > 65535:
                return _text(f"{name} 参数 {key} 不能大于 65535（收到 {args[key]}）", True)

        # enum 校验前置：vm_power(action="on") 这类立即给出合法值列表，少一轮试错
        for key, allowed in _SCHEMA_ENUMS.get(name, {}).items():
            if key in args and args[key] is not None and args[key] not in allowed:
                return _text(f"{name} 参数 {key} 值 {args[key]!r} 不合法，"
                             f"可选：{', '.join(allowed)}", True)

        if name == "vm_status":
            return _text(json.dumps(vm.status(), ensure_ascii=False, indent=2))

        if name == "vm_run":
            script = args.get("script") or ""
            if not script.strip():
                return _text("script 不能为空", True)
            r = vm.run(script, timeout=args.get("timeout"),
                       no_direct=args.get("no_direct", False),
                       direct_only=args.get("direct_only", False))
            return _text(_fmt(r), not r["ok"], preclipped=True)

        if name == "vm_exec":
            cmd = args.get("command") or ""
            if not cmd.strip():
                return _text("command 不能为空", True)
            r = vm.exec(cmd, timeout=args.get("timeout"),
                        no_direct=args.get("no_direct", False),
                        direct_only=args.get("direct_only", False))
            return _text(_fmt(r), not r["ok"], preclipped=True)

        if name == "vm_screenshot":
            return _text(vm.screenshot(args.get("path")))

        if name == "vm_type":
            vm.type_text(args["text"], delay=args.get("delay"))
            return _text(f"已输入 {len(args['text'])} 个字符")

        if name == "vm_paste":
            vm.paste_text(args["text"])
            return _text(f"已粘贴 {len(args['text'])} 个字符（支持中文）")

        if name == "vm_key":
            vm.key(args["keys"])
            return _text(f"已发送 {args['keys']}")

        if name == "vm_click":
            vm.click(args["x"], args["y"], args.get("button", 1))
            return _text(f"已点击 ({args['x']},{args['y']})")

        if name == "vm_power":
            r = vm.power(args["action"])
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_agent":
            act = args["action"]
            if act == "install":
                r = vm.agent_install()
            elif act == "stop":
                r = vm.agent_stop()
            elif act == "autostart":
                r = vm.agent_autostart(enable=True)
            elif act == "noautostart":
                r = vm.agent_autostart(enable=False)
            elif act == "autostart-status":
                r = vm.agent_autostart_status()
            else:
                r = {"alive": vm.agent_alive()}
                r["autostart"] = vm.agent_autostart_status().get("enabled")
            return _text(json.dumps(r, ensure_ascii=False, indent=2), r.get("ok") is False)

        if name == "vm_doctor":
            r = vm.doctor(fix_agent=args.get("fix", False))
            body = json.dumps(r, ensure_ascii=False, indent=2)
            return _text(body, not r["ok"])

        if name == "vm_put":
            r = vm.put(args["local_path"], args.get("name"))
            return _text(json.dumps(r, ensure_ascii=False, indent=2))

        if name == "vm_get":
            r = vm.get(args["path"], args.get("out"))
            return _text(json.dumps(r, ensure_ascii=False, indent=2))

        if name == "vm_history":
            r = vm.history(limit=args.get("limit", 10))
            return _text(json.dumps(r, ensure_ascii=False, indent=2))

        if name == "vm_result":
            r = vm.result(args["job"], head=args.get("head", 0), tail=args.get("tail", 0))
            # 与 _fmt 一致：去掉 r.ps1 标记行，正文走 _clip，不再让全文绕过上限（坑 16）
            body = _MARKER_RE.sub("", r["output"]).strip()
            body = _clip(body, r["job"])
            r["output"] = body
            return _text(json.dumps(r, ensure_ascii=False, indent=2), not r["ok"],
                         preclipped=True)

        if name == "vm_clean":
            dry = args.get("dry_run", False)
            hours, keep = args.get("hours", 24), args.get("keep", 20)
            if not dry and not args.get("confirm", False):
                # 与其他破坏性工具一致：先预览。hours=0/keep=0 可一次删光结果，
                # 不能让 AI 一句调用就无声删除历史排查证据。
                would = (f"清理 out/ 中超过 {hours} 小时且不在最近 {keep} 个内的任务结果文件"
                         f"（.done/.txt）")
                return _text(json.dumps(
                    {"ok": False, "preview": True, "would_do": would,
                     "message": f"[预览] {would}\n"
                                f"确认请传 confirm=true；只想看清单可传 dry_run=true。"},
                    ensure_ascii=False, indent=2), False)
            r = vm.clean(hours=hours, keep=keep, dry_run=dry)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_snapshot":
            act = args["action"]
            if act == "list":
                r = vm.snapshot_list()
            elif act == "create":
                r = vm.snapshot_create(args["name"])
            elif act == "revert":
                r = vm.snapshot_revert(args["name"], confirm=args.get("confirm", False))
            elif act == "delete":
                r = vm.snapshot_delete(args["name"], confirm=args.get("confirm", False),
                                       and_children=args.get("and_children", False))
            else:
                return _text(f"未知快照操作：{act}", True)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_pause":
            r = vm.pause(resume=args.get("resume", False))
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_file":
            act = args["action"]
            p = args["path"]
            if not isinstance(p, str) or not p.strip():
                return _text("vm_file 需要非空 path", True)
            c = args.get("confirm", False)
            if act in ("put", "get") and not args.get("local_path"):
                return _text(f"vm_file {act} 需要用 local_path 指定主机侧路径", True)
            if act == "rename" and not args.get("new_path"):
                return _text("vm_file rename 需要用 new_path 指定新路径", True)
            if act == "exists":
                r = vm.guest_file_exists(p)
            elif act == "dir_exists":
                r = vm.guest_dir_exists(p)
            elif act == "ls":
                r = vm.guest_list_dir(p)
            elif act == "put":
                r = vm.guest_copy_to(args["local_path"], p, confirm=c)
            elif act == "get":
                r = vm.guest_copy_from(p, args["local_path"], confirm=c)
            elif act == "rm":
                r = vm.guest_file_delete(p, confirm=c)
            elif act == "mkdir":
                r = vm.guest_mkdir(p, confirm=c)
            elif act == "rmdir":
                r = vm.guest_rmdir(p, confirm=c)
            elif act == "rename":
                r = vm.guest_rename(p, args["new_path"], confirm=c)
            else:
                return _text(f"未知文件操作：{act}", True)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_process":
            act = args["action"]
            if act == "list":
                r = vm.guest_processes()
            elif act == "kill":
                pid = args.get("pid")
                if pid is None:
                    return _text("vm_process kill 需要 pid", True)
                r = vm.guest_kill(pid, confirm=args.get("confirm", False))
            else:
                return _text(f"未知进程操作：{act}", True)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_net":
            act = args["action"]
            # mcp_tunnel_*：把客户机内 127.0.0.1 的 MCP 转发到虚拟网卡，供宿主机访问。
            # 宿主机本地 serve 需 CLI（长期占用进程），MCP 工具只做客户机侧管理+探测。
            if str(act).startswith("mcp_tunnel_"):
                ov = {}
                if args.get("target_port"):
                    ov["target_port"] = args["target_port"]
                if args.get("listen_port"):
                    ov["listen_port"] = args["listen_port"]
                try:
                    tun = McpTunnel(vm, ov or None)
                    sub = act[len("mcp_tunnel_"):]
                    if sub == "status":
                        r = tun.status()
                    elif sub == "start":
                        r = tun.start()
                    elif sub == "stop":
                        r = tun.stop()
                    else:
                        return _text(f"未知 mcp_tunnel 操作：{sub}", True)
                except TunnelError as e:
                    return _text(str(e), True)
                return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))
            # x64dbg_bridge_*：客户机 x64dbg-mcp stdio→TCP 桥接器，宿主机直连 25132。
            if str(act).startswith("x64dbg_bridge_"):
                ov = {}
                if args.get("bridge_port"):
                    ov["bridge_port"] = args["bridge_port"]
                try:
                    bridge = X64dbgBridge(vm, ov or None)
                    sub = act[len("x64dbg_bridge_"):]
                    if sub == "status":
                        r = bridge.status()
                    elif sub == "start":
                        r = bridge.start(force=True)
                    elif sub == "stop":
                        r = bridge.stop()
                    else:
                        return _text(f"未知 x64dbg_bridge 操作：{sub}", True)
                except TunnelError as e:
                    return _text(str(e), True)
                return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))
            # httpdbg_bridge_*：客户机 HTTP Debugger MCP（exe 型 stdio）→TCP 桥接器，宿主机直连 25133。
            if str(act).startswith("httpdbg_bridge_"):
                ov = {}
                if args.get("bridge_port"):
                    ov["bridge_port"] = args["bridge_port"]
                if args.get("command"):
                    ov["command"] = args["command"]
                try:
                    bridge = HttpDebuggerBridge(vm, ov or None)
                    sub = act[len("httpdbg_bridge_"):]
                    if sub == "status":
                        r = bridge.status()
                    elif sub == "start":
                        r = bridge.start(force=True)
                    elif sub == "setup":
                        r = bridge.setup()
                    elif sub == "stop":
                        r = bridge.stop()
                    else:
                        return _text(f"未知 httpdbg_bridge 操作：{sub}", True)
                except TunnelError as e:
                    return _text(str(e), True)
                return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))
            if act.startswith("pf_") and not args.get("network"):
                return _text("pf_list / pf_set / pf_del 需要 network（如 vmnet8）", True)
            if act == "pf_set" and not all(
                    args.get(k) is not None for k in ("host_port", "guest_ip", "guest_port")):
                return _text("pf_set 需要 host_port / guest_ip / guest_port", True)
            if act == "pf_del" and args.get("host_port") is None:
                return _text("pf_del 需要 host_port", True)
            if act == "ip":
                r = vm.guest_ip(wait=args.get("wait", False))
            elif act == "host_networks":
                r = vm.host_networks()
            elif act == "tools":
                r = vm.tools_state()
            elif act == "pf_list":
                r = vm.port_forward_list(args["network"])
            elif act == "pf_set":
                r = vm.port_forward_set(args["network"], args.get("protocol", "tcp"),
                                        args["host_port"], args["guest_ip"], args["guest_port"],
                                        args.get("description", ""), confirm=args.get("confirm", False))
            elif act == "pf_del":
                r = vm.port_forward_delete(args["network"], args.get("protocol", "tcp"),
                                           args["host_port"], confirm=args.get("confirm", False))
            else:
                return _text(f"未知网络操作：{act}", True)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_variable":
            act = args["action"]
            scope = args.get("scope", "runtimeConfig")
            if act == "get":
                r = vm.variable_read(args["name"], scope=scope)
            elif act == "set":
                r = vm.variable_write(args["name"], args["value"], scope=scope,
                                      confirm=args.get("confirm", False))
            else:
                return _text(f"未知变量操作：{act}", True)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_device":
            r = vm.device_switch(args["name"], connect=(args["action"] == "connect"),
                                 confirm=args.get("confirm", False))
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_batch":
            cmds = args["commands"]
            if not cmds:
                return _text("vm_batch 的 commands 不能为空数组", True)
            if any(not isinstance(c, str) or not c.strip() for c in cmds):
                return _text("vm_batch 的 commands 每条都必须是非空字符串", True)
            r = vm.batch(cmds, timeout=args.get("timeout"),
                         parallel=args.get("parallel", False),
                         stop_on_error=args.get("stop_on_error", False))
            body = json.dumps(r, ensure_ascii=False, indent=2)
            if len(body) > MAX_TEXT:
                # 批量输出超长时逐条压到 1200 字符，尽量保住结构还能整段解析
                slim = dict(r)
                slim["results"] = [dict(x, output=_clip(x.get("output", "")[:1200],
                                                        x.get("job")))
                                   for x in r["results"]]
                slim["truncated"] = True
                body = json.dumps(slim, ensure_ascii=False, indent=2)
                if len(body) > MAX_TEXT:
                    body = _clip(body)
                    preclipped = True
                else:
                    preclipped = False
            else:
                preclipped = False
            return _text(body, not r["ok"], preclipped=preclipped)

        if name == "vm_http":
            act = args.get("action", "status")
            http_preclipped = False
            if act == "status":
                h = vm.http_config(vm.cfg)
                # token 是明文凭据，绝不回给 MCP 客户端；只告诉它是否已设置。
                public = {k: v for k, v in (h or {}).items() if k != "token"}
                r = {"configured": bool(h), "alive": vm.http_alive() if h else False,
                     "token_set": bool(h and h.get("token")), **public}
            elif act == "install":
                r = vm.http_install()
            elif act == "stop":
                r = vm.http_stop()
            elif act == "test":
                script = args.get("script") or "'http-ok-' + $env:COMPUTERNAME"
                code, out = vm.http_exec(script)
                # 防御纵深：core.http_exec 出口已脱敏，但客户机脚本可能回显
                # X-VMMCP-Token 请求头，这里再用 vm 的凭据集过滤一次，避免
                # 将来 http_exec 被 mock/重构时明文 token 沿响应链泄露。
                # 真实 VM 总有 _redact；测试里的轻量 FakeVM 可能没有，降级跳过。
                _redact = getattr(vm, "_redact", None)
                out = _redact(out.strip()) if _redact else out.strip()
                # 用户可传任意 script，output 可能几十万字符。其他执行类工具都走
                # _clip 受 mcp_max_text 约束，这里不能成为绕过上限的出口。
                out = _clip(out)
                r = {"ok": code == 0, "exit_code": code, "output": out}
                http_preclipped = True
            else:
                return _text(f"vm_http 未知 action：{act}", True)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), not r.get("ok", True),
                         preclipped=http_preclipped)

        if name == "vm_relax_security":
            r = vm.relax_security(restore=args.get("restore", False))
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_setup_debug":
            r = vm.setup_debug(relax=not args.get("no_relax", False),
                               install_http=not args.get("no_http", False),
                               install_agent=not args.get("no_agent", False))
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_setup_tools":
            r = vm.setup_tools(action=args.get("action", "setup"),
                               tools_relative=args.get("tools_relative"),
                               launcher_name=args.get("launcher_name"),
                               no_map=args.get("no_map", False),
                               no_trust=args.get("no_trust", False),
                               no_shortcuts=args.get("no_shortcuts", False),
                               no_verify=args.get("no_verify", False))
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        # ---- 扩展后端（v3.0.0）----
        if name == "vm_capabilities":
            r = vm.ext_capabilities()
            return _text(json.dumps(r, ensure_ascii=False, indent=2), False)

        if name == "vm_list":
            r = vm.vm_list(source=args.get("source", "all"))
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_use":
            r = vm.vm_use(args["target"])
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_lifecycle":
            # 统一小写再判断：下游 vmware_ext 全部 .lower()，若这里大小写敏感，
            # 传 'CLONE' 之类会绕过预览闸门直接执行破坏性操作。
            act = str(args["action"]).strip().lower()
            c = args.get("confirm", False)
            needs_confirm = act in ("clone", "create", "upgrade")
            if needs_confirm and not c:
                would = {
                    "clone": f"克隆当前 VM 到 {args.get('dest_path') or '(未给 dest_path)'}",
                    "create": f"新建 VM {args.get('name') or '(未给 name)'} 到 {args.get('dir_path') or '(未给 dir_path)'}",
                    "upgrade": "升级当前 VM 的硬件格式",
                }[act]
                return _text(json.dumps(
                    {"ok": False, "preview": True, "would_do": would,
                     "message": f"[预览] {would}\n确认请传 confirm=true。"},
                    ensure_ascii=False, indent=2), False)
            if act == "clone":
                if not args.get("dest_path"):
                    return _text("vm_lifecycle clone 需要 dest_path", True)
                r = vm.vm_clone(args["dest_path"], args.get("clone_type", "full"),
                                args.get("snapshot", ""), args.get("clone_name", ""),
                                confirm=c)
            elif act == "create":
                if not args.get("name") or not args.get("dir_path"):
                    return _text("vm_lifecycle create 需要 name 和 dir_path", True)
                r = vm.vm_create(args["name"], args["dir_path"],
                                 args.get("guest_type") or "windows9-64", confirm=c)
            else:
                r = vm.vm_upgrade(confirm=c)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_hardware":
            # 与 vmcore.hardware 一致地归一化大小写：避免 'QUERY' 被误判为写操作、
            # 或自定义大小写组合绕过只读判断。
            group = str(args["group"]).strip()
            act = str(args["action"]).strip().lower()
            c = args.get("confirm", False)
            # query 类只读，不需要 confirm；其余都是写操作
            read_actions = ("query",)
            if act not in read_actions and not c:
                return _text(json.dumps(
                    {"ok": False, "preview": True,
                     "would_do": f"vm_hardware(group='{group}', action='{act}')",
                     "message": f"[预览] 将修改虚拟机硬件配置。确认请传 confirm=true。"},
                    ensure_ascii=False, indent=2), False)
            # 透传全量参数：schema 新增参数时无需再改这里（之前是硬编码白名单，
            # 曾留下 `kw = dict(args)` 的死代码，且新参数会被静默丢弃）。
            # group/action/confirm 是分派用字段，不下传给硬件实现。
            r = vm.hardware(group, act,
                            confirm=c,
                            **{k: v for k, v in args.items()
                               if k not in ("group", "action", "confirm")})
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_tools_ext":
            act, c = str(args["action"]).strip().lower(), args.get("confirm", False)
            if act in ("install", "upgrade") and not c:
                return _text(json.dumps(
                    {"ok": False, "preview": True, "would_do": f"vmcli Tools {act}",
                     "message": f"[预览] 将执行 VMware Tools {act}。确认请传 confirm=true。"},
                    ensure_ascii=False, indent=2), False)
            r = vm.tools_action(act, confirm=c)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_template":
            act, c = str(args["action"]).strip().lower(), args.get("confirm", False)
            if not c:
                return _text(json.dumps(
                    {"ok": False, "preview": True,
                     "would_do": f"模板 {act}: {args.get('template_path')}",
                     "message": f"[预览] 将执行模板 {act}。确认请传 confirm=true。"},
                    ensure_ascii=False, indent=2), False)
            r = vm.template_action(act, template_path=args["template_path"],
                                   name=args.get("name", ""), dest_path=args.get("dest_path", ""),
                                   confirm=c)
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        if name == "vm_rest":
            group = str(args["group"]).strip()
            act = str(args["action"]).strip().lower()
            c = args.get("confirm", False)
            destructive = {"delete", "clone", "create", "set", "update"}
            if act in destructive and not c:
                return _text(json.dumps(
                    {"ok": False, "preview": True,
                     "would_do": f"REST {group} {act}",
                     "message": f"[预览] 将执行 REST {group}/{act}。确认请传 confirm=true。"},
                    ensure_ascii=False, indent=2), False)
            # update 的 0 是 schema 默认值，表示"不改"而非"设为 0"（设 0 会非法）。
            # 转成 None，让 rest_action/vm_update 跳过该字段。
            cpu = args.get("cpu", 0) or None
            mem = args.get("memory_mb", 0) or None
            r = vm.rest_action(group, act,
                               confirm=c,
                               vm_id=args.get("vm_id", ""), name=args.get("name", ""),
                               state=args.get("state", ""), nic_type=args.get("type", "nat"),
                               index=args.get("index", 0), cpu=cpu,
                               memory_mb=mem,
                               folder_id=args.get("folder_id", ""), host_path=args.get("host_path", ""),
                               vmnet=args.get("vmnet", ""), protocol=args.get("protocol", "tcp"),
                               port=args.get("port", 0), guest_ip=args.get("guest_ip", ""),
                               guest_port=args.get("guest_port", 0))
            return _text(json.dumps(r, ensure_ascii=False, indent=2), _is_error(r))

        return _text(f"未知工具：{name}", True)

    except VMError as e:
        # 业务错误（文件不存在 / 参数非法 / 闸门拒绝等）是预期情况，只返回消息：
        # 带 traceback 既暴露内部路径、又给 AI 一堆无用的堆栈噪音。
        return _text(f"{e}", True)
    except Exception as e:
        # 真正的意外异常才附堆栈，便于定位 bug；仍不让 MCP 进程因单个工具崩掉
        return _text(f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}", True)


# --------------------------------------------------------------------------
# JSON-RPC / MCP 分发
# --------------------------------------------------------------------------
def handle(vm: VM, req: dict):
    """返回响应 dict；对通知返回 None。"""
    # 非对象请求（畸形 batch 元素）先挡掉，否则下面的 req.get 会抛异常拖垮整批（坑 16）
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "请求必须是 JSON 对象"}}

    def invalid(msg):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": msg}}

    # JSON-RPC 2.0 §4：method 必须是字符串，jsonrpc 必须是 "2.0"，id 只能是
    # 字符串/数字/null。旧实现把缺 method 的对象回成"不支持的方法：None"，
    # 把 {"id": {}} 当正常请求——严格客户端会判定协议违规。
    if req.get("jsonrpc", "2.0") != "2.0":
        return invalid(f"jsonrpc 必须是 \"2.0\"，实际 {req.get('jsonrpc')!r}")
    method = req.get("method")
    if not isinstance(method, str) or not method.strip():
        return invalid(f"method 必须是非空字符串，实际 {method!r}")
    rid = req.get("id")
    if "id" in req and rid is not None and (
            isinstance(rid, bool) or not isinstance(rid, (str, int, float))
            or (isinstance(rid, float) and not math.isfinite(rid))):
        return invalid(f"id 必须是字符串/数字/null，实际 {type(rid).__name__}")
    raw_params = req.get("params")

    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def err(code, message):
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}

    # JSON-RPC 2.0 的 params 必须是 object 或 by-position array；本服务端只实现
    # 命名参数。旧实现把 list/string 静默改成 {}，调用方以为参数生效，实际全用默认值，
    # 排查时极难发现。现在明确回 -32602，避免"看似成功、实际没生效"。
    if raw_params is not None and not isinstance(raw_params, dict):
        return err(-32602, "params 必须是对象")
    params = raw_params or {}

    # 通知（无 id）不需要响应。JSON-RPC 2.0 §4：任何不带 id 的请求都是通知，
    # 服务端【不得】回应——不只是 notifications/ 前缀的方法。此前无 id 的
    # tools/list 会错误地回一个 id:null 响应，严格客户端会当协议违规。
    # 注意用 "id" not in req 而非 rid is None：显式 "id": null 仍按请求回应。
    if "id" not in req:
        return None

    if method == "initialize":
        want = params.get("protocolVersion") or DEFAULT_PROTOCOL
        # 客户端版本不支持时回退到默认值，并告知它我们实际用的版本
        agreed = want if want in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        return ok({
            "protocolVersion": agreed,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": SERVER_INSTRUCTIONS,
        })

    if method == "ping":
        return ok({})

    if method == "tools/list":
        return ok({"tools": TOOLS})

    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return err(-32602, "tools/call 需要非空字符串 name")
        args = params.get("arguments")
        if args is None:
            args = {}
        # 不能写 `params.get("arguments") or {}`：空数组 [] 是假值，会被
        # 悄悄换成 {} 并执行工具，调用方以为自己传了参数，实际全用默认值。
        if not isinstance(args, dict):
            return err(-32602, "arguments 必须是对象")
        return ok(call_tool(vm, name, args))

    if method in ("resources/list", "prompts/list"):
        key = "resources" if method.startswith("resources") else "prompts"
        return ok({key: []})

    return err(-32601, f"不支持的方法：{method}")


def _reject_json_constant(value):
    """拒绝 JSON 标准之外的 NaN/Infinity/-Infinity。"""
    raise ValueError(f"非法 JSON 常量：{value}")


def serve(vm: VM):
    """stdio 主循环：一行一条 JSON。"""
    # 用 UTF-8 且不缓冲，避免中文/大输出被截断
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass

    def emit(out) -> bool:
        """写一条响应。客户端提前关闭管道时返回 False，通知主循环干净退出，
        而不是让 BrokenPipeError 冒泡到 main() 刷一屏 stack trace。"""
        if out is None:
            return True
        try:
            line = json.dumps(out, ensure_ascii=False)
        except Exception as e:
            # 响应本身序列化失败也不能让 stdio 主循环崩掉（v2.8.0）：降级成一条错误响应。
            line = json.dumps({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32603,
                                         "message": f"响应序列化失败：{type(e).__name__}: {e}"}},
                              ensure_ascii=False)
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
            return True
        except (BrokenPipeError, OSError):
            return False

    # 逐行读但限制单行长度：readline(limit) 最多读 limit 个字符。
    # 若读满且没有换行，说明这一行超长，先把剩余部分读到换行丢弃，再回一个错误——
    # 否则客户端误传一个几百 MB 的 script 会让 json.loads 直接吃光内存。
    while True:
        raw = sys.stdin.readline(MAX_STDIN_LINE)
        if not raw:
            break  # EOF
        if len(raw) >= MAX_STDIN_LINE and not raw.endswith("\n"):
            while True:
                tail = sys.stdin.readline(MAX_STDIN_LINE)
                if not tail or tail.endswith("\n"):
                    break
            if not emit({"jsonrpc": "2.0", "id": None,
                         "error": {"code": -32600,
                                   "message": f"请求行超过 {MAX_STDIN_LINE} 字符上限，已丢弃；"
                                              f"请分批传入大脚本或用 vm_put 上传文件"}}):
                break
            continue

        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            out = {"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "JSON 解析失败"}}
        else:
            if isinstance(req, list):
                # 逐条独立处理：一条畸形消息不能让整批请求一起失败（坑 16）。
                # JSON-RPC 2.0 §6：全为通知的批次【不得】返回任何响应；空数组本身
                # 是非法请求，必须回 -32600。旧实现两者都 emit "null"，严格客户端
                # 会把这行非响应内容当成协议违规并断开连接。
                if not req:
                    out = {"jsonrpc": "2.0", "id": None,
                           "error": {"code": -32600, "message": "批量请求不能为空数组"}}
                else:
                    res = []
                    for q in req:
                        try:
                            one = handle(vm, q)
                        except Exception as e:
                            one = {"jsonrpc": "2.0", "id": None,
                                   "error": {"code": -32603,
                                             "message": f"内部错误：{type(e).__name__}: {e}"}}
                        if one is not None:
                            res.append(one)
                    # 没有可回复的消息时 out=None，emit() 会跳过，不写任何字节。
                    out = res if res else None
            else:
                # 单条请求同样要有兜底（v2.8.0）：之前只有 batch 分支包了 try，
                # 单条 handle 若意外抛异常会直接终止 MCP 进程——两种路径必须对称。
                try:
                    out = handle(vm, req)
                except Exception as e:
                    out = {"jsonrpc": "2.0", "id": req.get("id") if isinstance(req, dict) else None,
                           "error": {"code": -32603,
                                     "message": f"内部错误：{type(e).__name__}: {e}"}}
        if not emit(out):
            break  # 客户端已断开，停止读循环；main() 的 finally 会正常 close()。


def main():
    # VM_MCP_CONFIG 可指定替代配置：CI / 全新 clone 没有含凭据的 config.json 时
    # 仍可用 config.example.json 启动，不必把测试配置写进项目目录。
    cfg = Config.load(os.environ.get("VM_MCP_CONFIG") or None)
    # 启动时用 config.json 的真实值改写 schema default，让 tools/list 与运行时一致
    apply_config_defaults(cfg)
    vm = VM(cfg)
    try:
        serve(vm)
    except KeyboardInterrupt:
        pass
    except (BrokenPipeError, ConnectionResetError):
        # 客户端在响应写出前就断开；stdio 场景属正常终止，不刷栈。
        pass
    finally:
        vm.close()
        # Python 退出时会再次 flush stdout；若管道已断会打印 "Exception ignored"。
        # 把 stdout 指向 /dev/null，让最后的 flush 静默成功。
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except Exception:
            pass


if __name__ == "__main__":
    main()
