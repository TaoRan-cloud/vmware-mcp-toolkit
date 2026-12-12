# 虚拟机操作工具（vmctl + MCP）

在 **VMware Workstation 本地虚拟机**里执行命令、取回结果、截屏、键鼠操作的一站式工具。

> 为什么要有它：这套操作以前每次都要重新摸索，花了大半天才跑通一次。
> 这里把通道、参数、以及所有踩过的坑全部固化下来，下次直接用。

---

## 一、先说清楚定位

参考项目 [2501-ai/vmware-mcp](https://github.com/2501-ai/vmware-mcp) 是基于 `govc` 的 **vSphere/vCenter** MCP 服务，
管的是虚拟机生命周期（开关机、快照、磁盘、网络、数据存储），**它不能进入虚拟机内部执行命令**。

本工具解决的是另一个问题：**Workstation 本地虚拟机、没有 guest 账号密码**的情况下，
怎么稳定地在里面跑命令、拿结果。思路借鉴它的"工具化 + MCP 暴露"，底层换成两条实测可用的通道。

---

## 二、工作原理

### 通道一：共享盘任务投递（主通道，免键盘）

```
主机                                         客户机
─────────────────────────────────────────────────────────────
D:\v\in\job.ps1        ──共享盘──▶   Z:\D\v\in\job.ps1
                                          │
                                     r.ps1 扫描并执行
                                          │
D:\v\out\job.txt       ◀──共享盘──   Z:\D\v\out\job.txt
D:\v\out\job.done      ◀──共享盘──   完成标记（内容是退出码）
```

客户机侧由谁去"取任务"，有两种方式：

| 方式 | 说明 | 是否要键盘 |
|---|---|---|
| **常驻代理 agent** | `agent.ps1` 每 2 秒轮询一次，写心跳 `heartbeat.txt` | **不需要**（装一次即可） |
| **短启动器** | 用 VNC 在运行框敲一条命令触发一次性扫描 | 需要（兜底用） |

有代理时，主机只投文件，**完全零键盘交互**，单次执行约 1 秒。

### 通道二：VNC 键鼠（辅助）

截屏、点击、按键、输入文字。虚拟机需开启 VNC（Workstation：编辑虚拟机设置 → 选项 → VNC 连接）。

### 通道三：vmrun 直连（最快，需 guest 凭据）

填入客户机管理员账号密码后，`runProgramInGuest` 可直接执行命令，
**不走 VNC、不受弹窗/session/剪贴板影响**，单次约 1.4 秒。
关键技巧：vmrun 把带空格的参数当一个整体传，`cmd /c`/`powershell -Command` 会解析失败；
改用 `powershell -EncodedCommand <base64(UTF-16LE)>` 单参数即可完美执行（已实测）。

三条执行通道按优先级自动选择与降级：**direct → agent → vnc**。
direct 用 UNC 路径 `\\vmware-host\Shared Folders\D\v\` 访问共享目录
（vmrun 独立 session 里没有 Z: 映射，但 UNC 可见）。

### 通道四：vmrun 电源控制

开关机/挂起/查询状态，**不需要 guest 凭据**。

---

## 三、一次性准备

1. **虚拟机开启 VNC**，端口 5900，设一个密码（本机是 `ww`）。
2. **确认共享目录已映射**：主机 `D:\` → 客户机 `Z:`。
   验证：客户机里 `Test-Path Z:\D\` 返回 `True`。
3. **确认客户机 PowerShell 可用**（Windows 自带，无需额外安装）。
4. 主机侧装依赖：`pip install vncdotool`（截屏还需 `pillow`，vncdotool 会一并装）。
5. **（推荐）在 config.json 填 guest 凭据**：`guest.user` / `guest.password`。
   填了就自动启用 direct 直连通道，最快最稳；留空则回退到 agent/vnc。

---

## 四、快速开始

```bat
cd /d E:\虚拟机MCP

:: 1. 看状态
python vmctl.py status

:: 2. 一键自检（强烈建议：每次调试前先跑，绿色再动手）
python vmctl.py doctor

:: 3. 装常驻代理 + 开机自启（只需一次，之后重启虚拟机也免键盘）
python vmctl.py agent install
python vmctl.py agent autostart

:: 4. 在虚拟机里执行命令
python vmctl.py exec "hostname"
python vmctl.py run examples\demo.ps1

:: 5. 截屏
python vmctl.py shot
```

> **`doctor` 是你的第一道防线**：它一次检查配置、电源、VNC、共享盘、代理、命令执行 7 项，
> 任何一项红了都会给出具体修复命令。加 `--fix` 可在自检时顺手修复代理：
> `python vmctl.py doctor --fix`

执行效果：

```
--- ok=True exit=0 mode=agent job=j20261210_111944_903 1.01s
=== job: j20261210_111944_903 | start: 2026-12-10 11:18:43 ===
2026-12-10 11:18:43
TrainingVM
=== exit: 0 | end: 2026-12-10 11:18:43 ===
```

`mode=agent` 表示走的免键盘通道；`mode=vnc` 表示靠 VNC 敲启动器触发的。

---

## 五、命令参考

| 命令 | 作用 |
|---|---|
| `vmctl.py doctor [--fix]` | **一键自检整条链路**，红项给修复命令；`--fix` 自动修代理 |
| `vmctl.py status` | 电源 / VNC / 共享盘 / 直连 / 代理 五项状态 |
| `vmctl.py shot [-o 路径]` | 截屏，默认存 `D:\v\debug\` |
| `vmctl.py run <脚本.ps1>` | 执行 PowerShell 脚本文件（`-` 表示从 stdin 读） |
| `vmctl.py run --cmd "命令"` | 直接执行一段命令 |
| `vmctl.py exec "命令"` | 上面那条的简写 |
| `run/exec --no-direct` | 禁用直连，强制走 agent/vnc（诊断用） |
| `run/exec --direct-only` | 只用直连，失败即报错不降级（诊断直连本身） |
| `vmctl.py type "文字"` | 向当前焦点窗口逐字符输入（仅 ASCII） |
| `vmctl.py paste "文字"` | 通过剪贴板粘贴（中文/长文本；受 VNC session 限制，不保证所有窗口） |
| `vmctl.py key win-r` | 发送组合键（`win-r` / `ctrl-a` / `alt-f4` / `enter` / `esc`） |
| `vmctl.py click 400 300` | 鼠标点击（`--button 3` 右键） |
| `vmctl.py power start\|stop\|reset\|suspend\|status` | 电源操作，无需凭据 |
| `vmctl.py agent install\|stop\|status` | 常驻代理管理 |
| `vmctl.py agent autostart\|noautostart\|autostart-status` | 代理**开机自启**的注册 / 取消 / 查询 |
| `vmctl.py put <本地文件>` | 放进共享盘，返回客户机路径 |
| `vmctl.py get <主机路径> [-o 目标]` | 从共享盘取回文件 |
| `vmctl.py history [-n 10]` | 回看最近执行记录（时间 / job / 退出码 / 输出摘要） |
| `vmctl.py result <job> [--head N] [--tail N]` | 回看某个 job 的输出（支持前缀，可只取前/后 N 字符） |
| `vmctl.py clean [--hours 24] [--keep 20] [--dry-run]` | 清理过期结果残留；`--dry-run` 只列不删 |
| `vmctl.py launch [--agent]` | 仅触发一次执行（调试用） |
| `vmctl.py mcp` | 启动 MCP 服务端（stdio） |
| `vmctl.py snapshot list\|create\|revert\|delete [名]` | **快照管理**；revert/delete 需 `--confirm` |
| `vmctl.py pause [--resume]` | 暂停 / 继续虚拟机 |
| `vmctl.py gx <动作> <路径>` | **客户机文件/目录**（vmrun 凭据直连）：`exists`/`dir-exists`/`ls`/`put`/`get`/`rm`/`mkdir`/`rmdir`/`rename`；写操作需 `--confirm` |
| `vmctl.py ps [list\|kill [PID]]` | 客户机进程列表 / 结束进程（kill 需 `--confirm`） |
| `vmctl.py net <动作>` | 网络：`ip`/`host-networks`/`tools`/`pf-list`/`pf-set`/`pf-del`（pf 增删改需 `--confirm`） |
| `vmctl.py var get\|set <名> [值]` | 读/写 VM 变量（`--scope runtimeConfig\|guestEnv\|guestVar`；set 需 `--confirm`） |
| `vmctl.py device connect\|disconnect <设备>` | 连接/断开虚拟设备（需 `--confirm`） |
| `vmctl.py batch "命令1;命令2"` | **批量执行**（按行或分号拆，引号/反引号里的分号不会被拆开；`--parallel` 并行） |

> **破坏性操作两段式**：`snapshot revert/delete`、`gx rm/rmdir/put/get/mkdir/rename`、
> `ps kill`、`net pf-set/pf-del`、`var set`、`device connect/disconnect` 默认只返回
> **预览**（`preview:true` + `would_do`），加 `--confirm`（MCP 里传 `confirm:true`）才真正执行。
> 防止误操作把调试环境搞坏。
>
> **客户机路径写法**：`gx` 的路径是 Windows 客机路径，如 `C:\Users\Administrator\Desktop\x.txt`。
> 在 shell 里反斜杠易被转义，建议用引号包住整个路径；MCP 调用直接传正常字符串即可。

**代理开机自启**（推荐常开）：`agent autostart` 会在客户机 `HKCU\...\Run` 写一条，
登录时静默运行 `autostart.ps1`。自启命令写的是 **UNC 路径**（`\\vmware-host\Shared Folders\D\v\...`），
不是 `Z:`——登录瞬间盘符映射往往还没建立，用 `Z:` 会直接"找不到文件"导致代理起不来。

脚本自身也做三层兜底：`-Root` 参数 → UNC → `D://v`（setup_tools 的持久映射）→ `Z://D//v`，
最多等 180 秒，并且会检查心跳避免多实例。这样虚拟机重启后不用再手动 `agent install`。
日志在客户机 `%APPDATA%\vm-mcp\autostart.log`。
`agent autostart-status` 会顺带检查已注册的命令是否还在用 `Z:`，是的话直接给 `warning` 提示重跑。

通用参数：`--json`（机器可读输出）、`-v`（调试日志到 stderr）、`--config <路径>`
—— 这三个放在子命令**前后都可以**，例如 `vmctl.py power status --json` 与 `vmctl.py --json power status` 等价。
`--version` 打印 MCP server 版本（如 `vmware-workstation-mcp 2.3.0 (vmctl)`）。

`run` 的选项：`--timeout 秒`、`--retries N`、`--no-agent`（强制走 VNC 触发）。
**`--timeout` 是所有通道共享的总预算**（默认 120 秒）：直连/代理/VNC 逐级降级时共用这一份时间，
剩余预算不足就停止降级并立即返回"通道尝试明细"，不会再出现三层各等满、卡 4～5 分钟的情况。

---

## 六、MCP 接入

已注册到 `C:\Users\one\.workbuddy\mcp.json`：

```json
"vmware-vm": {
  "command": "C:\\Users\\one\\.workbuddy\\binaries\\python\\versions\\3.13.12\\python3.exe",
  "args": ["E:\\虚拟机MCP\\vm_mcp.py"]
}
```

**注意**：新加的 MCP 不会自动生效。需要到 **连接器管理页右上角的自定义连接器入口**，
找到 `vmware-vm` 点一次 **「信任」**，然后重启会话。

**给 AI 的用法指引（v2.8.0）**：`initialize` 响应里带 `instructions` 字段（MCP 规范标准字段），
client AI 在调用工具前会先读到——里面写清了黄金路径：跑脚本用 `vm_run` 一次调用拿结果、
中文用 `vm_paste`、输出截断用 `vm_result(tail=N)`、破坏性操作先预览再 `confirm=true`、
通道自动降级无需干预。这样 AI 不用逐一试错 28 个工具。

另外所有可选参数都补齐了 `default`（53/53），AI 看 schema 就知道默认超时 120s、
默认只预览不执行、默认协议 tcp 等，不用瞎猜。出错提示也统一改成"MCP 工具名优先、
CLI 命令作补充"，AI 客户端照着就能自己修。

暴露的 28 个工具（server v2.8.0）：

| 工具 | 说明 |
|---|---|
| `vm_status` | 查状态（含直连通道是否可用） |
| `vm_doctor` | **一键自检整条链路**（可传 `fix:true` 自动修代理），建议每次先调 |
| `vm_run` | 执行一段 PowerShell，返回输出+退出码（支持 `no_direct`/`direct_only`；`timeout` 为总预算） |
| `vm_exec` | 执行一条命令（同样支持 `no_direct`/`direct_only`） |
| `vm_batch` | **批量执行多条命令**（`commands` 数组，`parallel` 可选）——一次调用省多次往返 |
| `vm_screenshot` | 截屏，返回 PNG 路径 |
| `vm_type` / `vm_paste` / `vm_key` / `vm_click` | 键鼠操作（paste 支持中文） |
| `vm_power` | 电源操作 |
| `vm_pause` | 暂停 / 继续虚拟机（`resume:true` 继续） |
| `vm_agent` | 代理 install/stop/status + autostart/noautostart/autostart-status |
| `vm_put` / `vm_get` | 文件送进共享盘 / 从共享盘取回 |
| `vm_history` | 回看最近执行记录（可传 `limit`） |
| `vm_result` | 回看某个 job 的输出（支持 `head`/`tail` 分段，带截断保护） |
| `vm_clean` | 清理过期结果残留（可传 `hours`/`keep`/`dry_run`） |
| `vm_snapshot` | **快照 list/create/revert/delete**（后两个需 `confirm:true`） |
| `vm_file` | **客户机文件/目录**：exists/dir_exists/ls/put/get/rm/mkdir/rmdir/rename（写操作需 `confirm:true`） |
| `vm_process` | 客户机进程 list / kill（kill 需 `confirm:true`） |
| `vm_net` | 网络：ip/host_networks/tools/pf_list/pf_set/pf_del（改需 `confirm:true`） |
| `vm_variable` | 读/写 VM 变量（set 需 `confirm:true`） |
| `vm_device` | 连接/断开虚拟设备（需 `confirm:true`） |
| `vm_http` | **HTTP 备用通道**：status/install/stop/test。direct/agent/VNC 卡死时 run() 自动降级走它 |
| `vm_relax_security` | 调试机取消防护（防火墙/Defender/SmartScreen/UAC/IE ESC），`restore:true` 回滚 |
| `vm_setup_debug` | **一键配置新调试机**：取消防护 + HTTP 通道 + 常驻代理，幂等 |
| `vm_setup_tools` | **共享 D: 调试工具全部可用**：映射 D: 盘+登录自映射、信任 UNC、去 MOTW、生成/修复快捷方式、启动验证（action=setup/verify/list/unmap） |

> **大输出保护**：单条工具回复的正文上限 18000 字符（日志动辄几十万字符，原样塞进 JSON-RPC 会让客户端卡死）。超长时保留头 70% + 尾 20%，中间标注省略量，并给出 `job` 名。`vm_result` 同样受保护（不再能绕过上限）：默认截断，用 `tail=N` 取尾部报错、`head=N` 取开头，返回带 `total_chars`/`truncated`；`vm_batch` 超长时逐条压到 1200 字符。CLI 的 `vmctl result <job> --tail N` 不受此限制。

破坏性工具（snapshot revert/delete、file 写类、process kill、net pf_set/pf_del、
variable set、device）**不传 `confirm` 时只返回预览**，不实际操作。

服务端是**手写 JSON-RPC 2.0 over stdio，零第三方依赖**，`python3 vm_mcp.py` 直接能跑（server v2.2.0，28 个工具）。

---

## 六·五、v3.0 扩展能力：VM 生命周期 / 硬件配置 / Tools / 模板 / REST

参考 `vmware-mcp-master` 补齐了原来缺的一大块能力，但**坚持零依赖**，且**按本机 vmcli 实测语法实现**
（网上那份参考实现的 vmcli 参数用的是 `-c/-s/-i/-e` 选项，本机 17.x 的 vmcli 实际是位置参数，照抄全部跑不通）。

### 新增 8 个 MCP 工具（总数 28 → 36）

| 工具 | 说明 |
|---|---|
| `vm_capabilities` | 探测 vmcli.exe 路径 / vmrest 是否可用。**用新工具前先调它** |
| `vm_list` | 列出本机所有 VM（扫描常见目录 + vmrun 运行中 + 可选 REST），含名称/vmx 路径/是否运行 |
| `vm_use` | 切换后续工具的目标 VM（按名称或 vmx 路径，支持目录名如 `TrainingVM`），仅本会话，不改 config.json |
| `vm_lifecycle` | `clone` 克隆 / `create` 新建 / `upgrade` 升级硬件格式（破坏性，需 `confirm=true`） |
| `vm_hardware` | 硬件配置，按 `group`/`action` 分派（见下表），写操作需 `confirm=true` |
| `vm_tools_ext` | VMware Tools `query`/`install`/`upgrade`（vmcli，比 vmrun 版更完整） |
| `vm_template` | 模板 `create`/`deploy` |
| `vm_rest` | 可选 REST 后端（`vm`/`power`/`nic`/`folder`/`network`/`portforward`），需先启动 vmrest |

`vm_hardware` 的 `group` / `action`：

- `chipset`：`query` / `cpu(count)` / `memory(size_mb)` / `cores` / `threads`
- `disk`：`query` / `create(filepath,size_gb)` / `extend(label,size_gb)` / `purge(label)`
- `nic`：`query` / `connect(label,value)` / `network` / `present` / `connected` / `device` / `purge`
- `share`（HGFS 共享文件夹）：`query` / `enabled` / `path` / `name` / `read` / `write` / `present`
- `serial` / `sata` / `nvme`：`query` / `present(label,value)` / `purge(label)`
- `vprobes`：`query` / `enabled` / `load` / `reset`
- `config`：`query` / `set(key,value)`

`vmcli` 的 query 输出是 YAML，扩展层会解析出 `data` 字段（结构化 dict/list），原文本仍在 `output`。

### 多 VM 支持

原来只能操作 config.json 里写死的那台。现在：

```bat
python vmctl.py vmlist                  :: 列出所有 VM
python vmctl.py vmuse TrainingVM        :: 按名称/目录名切换
python vmctl.py hw chipset query        :: 后续命令都作用于新目标
```

MCP 里对应 `vm_list` → `vm_use(target=...)` → 其它工具。切换只改内存里的 `cfg['vmx']`，
不写回 config.json，重启会话自动恢复默认机。

### REST 是可选增强（默认不依赖）

vmrest 服务默认没启动、没配凭据。**不配也完全不影响**前面 7 个工具和原有 28 个工具。
要用时：

1. 配置凭据（密码读控制台，**普通管道输入无效**，须真实终端）：
   `"C:\Program Files\VMware\VMware Workstation\vmrest.exe" -C`
   依次输入用户名、密码、确认密码。密码复杂度：8–12 位、大小写字母+数字+特殊字符各至少一个。
   成功后写入 `%USERPROFILE%\vmrest.cfg`（密码为 bcrypt 哈希）。
   - 自动化场景可用 Git Bash 自带的 `winpty.dll` C API 驱动伪终端完成配置；
     实测有效（本项目当前凭据用户名 `vmmcp`，写入 v3.0 开发机）。
2. 启动服务：**通常无需手动做**。已配置 `vmrest.cfg` 时，首次调用 REST 工具会
   **自动后台拉起** vmrest.exe（脱离父进程，会话结束不被清理），等待端口就绪后继续请求；
   返回结果带 `autostarted: true` 表示本次为自动拉起。如需禁用自动拉起，
   设 `VMREST_NO_AUTOSTART=1`。手动启动命令：
   `"C:\Program Files\VMware\VMware Workstation\vmrest.exe" -p 8697`
   （默认 `127.0.0.1:8697`；API Explorer 在 `http://127.0.0.1:8697/`，
   Swagger spec 在 `/json/swagger.json`——端点格式以它为准）
3. 用 `vm_rest` 工具或设 `VMREST_USERNAME`/`VMREST_PASSWORD` 环境变量。

**多 VM 合并**：`vm_list` 会把 REST 发现的 VM 按 vmx 路径归一化合并进扫描结果
（同一台不重复、并补上 REST id）；REST-only 的 VM 有真实 vmx 路径时可直接用
`vm_use` 切换。认证失败（401/403）会明确提示检查凭据与环境变量。

REST 端点按 vmrest 自带 Swagger spec 实现（克隆 `POST /api/vms` body `{name,parentId}`；
电源 `PUT /api/vms/{id}/power` body 为 JSON 字符串；更新配置
`PUT /api/vms/{id}` body 为**扁平**的 `{"processors":8,"memory":8192}`，
不是嵌套 `cpu` 对象）。**没有照抄参考项目里可疑的端点**。

**实测状态**：只读端点 `vm list/get`、`power get`、`nic list`、`ip get`、
`sharedfolders list`、`vmnet list`、`portforward list` 均已对真实 vmrest 1.3.1 验证通过
（其中 `ip get` 在 VM 关机时返回 409、`portforward` 仅 NAT 网段可用，均为服务端正常校验）。
注意：vmrest 1.3.1 有服务端缺陷——`PUT /vms/{id}` 写入配置后会因
`uiProxy.ReloadUIVMState` panic（exit status 5）导致连接重置；**配置实际已写入**，
但需用 `vm_get` 或 `vm_hardware(chipset,query)` 复核，不要因报错盲目重试；
服务若卡住重启 vmrest 即可。客户端对这种连接重置已给出专门提示。

### 对应 CLI 命令

```bat
python vmctl.py caps                              :: 能力探测
python vmctl.py vmlist [--source all|vmx|running|rest]
python vmctl.py vmuse <名称或vmx路径>
python vmctl.py hw chipset query
python vmctl.py hw chipset memory --size-mb 8192 --confirm
python vmctl.py lifecycle clone D:\new.vmx --linked --confirm
python vmctl.py toolsx query|install|upgrade [--confirm]
python vmctl.py tpl create|deploy <模板.vmtx> [--confirm]
python vmctl.py restx vm list
```

破坏性操作同原有约定：不带 `confirm` 只返回预览。

### 回归测试

```bat
python -m unittest discover -s tests -v
```

覆盖 YAML 解析、REST 端点/body 构造、MCP 握手与工具表、确认闸门、CLI 帮助。

---

## 七、配置说明（config.json）

| 字段 | 含义 |
|---|---|
| `vmx` | 虚拟机 .vmx 路径（vmrun 用） |
| `vnc.host/port/password` | VNC 连接参数 |
| `share.host_root` | 主机上的共享目录，默认 `D:\v` |
| `share.guest_root` | 同一目录在客户机的路径，默认 `Z:\D\v` |
| `share.launcher` | 兜底触发命令，**不要改成 .cmd**（见坑 2） |
| `share.agent_launcher` | 启动代理的命令 |
| `share.guest_root_unc` | 直连通道用的 UNC 共享路径（vmrun 独立 session 里 Z: 不可见） |
| `guest.user/password` | 客户机管理员凭据，填了就启用 direct 直连通道（推荐） |
| `http.host/port/path/token/timeout` | **HTTP 备用通道**参数（默认 `192.168.169.128:8080/vmmcp/`），用 `vmctl http install` 部署 |
| `prefer_direct` | true 时优先走直连，失败自动降级 agent/http/vnc |
| `type_delay` | 每字符输入间隔，默认 0.012 秒 |
| `launch_retries` | VNC 触发失败重试次数 |
| `agent_heartbeat_seconds` | 心跳多少秒内算"代理存活" |
| `default_timeout` | 单条命令默认超时秒数，默认 120 |

### 凭据不要明文写进 config.json（推荐）

config.json 里的密码字段支持两种"外部注入"，**环境变量优先级最高**：

| 环境变量 | 覆盖字段 |
|---|---|
| `VM_GUEST_USER` | `guest.user` |
| `VM_GUEST_PASSWORD` | `guest.password` |
| `VM_VNC_PASSWORD` | `vnc.password` |
| `VM_VMX_PATH` | `vmx` |
| `VM_MCP_CONFIG` | MCP 服务端改读指定配置文件（CI/全新 clone 无 `config.json` 时用 `config.example.json`） |
| `VMRUN_PATH` | 指定 `vmrun.exe` 路径；未设置时按默认安装目录、PATH 依次探测 |

也可以在任何字符串值里写 `${环境变量名}` 占位符，加载时自动展开。

```bash
# 方式一：设环境变量（config.json 里可以留空或写占位符）
export VM_GUEST_PASSWORD='你的密码'
python vmctl.py status

# 方式二：config.json 里写占位符
"password": "${VM_GUEST_PASSWORD}"
```

不设环境变量时完全兼容旧行为（直接读 config.json 里的值）。这样把目录同步/分享出去时不会带出密码。

换一台虚拟机时，改 `vmx`、VNC 密码、`guest_root` 三处即可。

---

## 七·五、调试机一键配置 & HTTP 备用通道

虚拟机是纯调试用的话，新机器一条命令就能配好：

```bash
python vmctl.py setup          # 取消防护 + 部署 HTTP 通道 + 装常驻代理
python vmctl.py setup --json   # 看每步结果
```

`setup` 做三件事（全部走 direct 通道，幂等可重复执行）：
1. **关闭所有防护**：Windows 防火墙（3 个 profile）、Defender（实时/云/SmartScreen）、
   UAC、IE ESC。原值备份到客户机 `C:\ProgramData\VMMCP\security_backup.json`
2. **部署 HTTP 备用通道**：8080 端口 + 开机自启计划任务（SYSTEM 权限）
3. **启动常驻代理**

可单独用 `--no-relax` / `--no-http` / `--no-agent` 跳过某步。
防护回滚：`python vmctl.py relax --restore`（部分设置如 UAC 需重启客户机生效）。

### HTTP 备用通道解决什么

原来的执行链是 direct（vmrun）→ agent（共享盘）→ VNC。VNC 最容易卡（弹窗、
session、Twisted reactor）。HTTP 通道是**完全独立的第四条路**：客户机常驻
PowerShell HttpListener 监听 8080，宿主用 HTTP POST 触发共享盘的 r.ps1 扫描任务，
结果仍从共享盘读——**语义与 direct 一致，不会重复执行任务**。

- 当 direct 卡死/失败、agent 不在线时，`run()` 会**自动降级走 http**（在 VNC 之前）
- 实测：direct 通道抛异常时，0.27s 内自动走 http 拿到结果；`http test` 单条 0.019s
- 探活失败不浪费超时（3s 快速探测），未部署时静默跳过不影响原有通道

管理命令：

```bash
python vmctl.py http status    # 探活
python vmctl.py http install   # 部署（幂等）
python vmctl.py http test      # 发一条命令测试
python vmctl.py http stop      # 停止并删除计划任务
```

安全：仅监听客户机固定 IP（`config.json` 的 `http.host`），带 `X-VMMCP-Token` 鉴权，
开机自启靠计划任务。**仅限隔离的调试网络使用，不要暴露到公网。**

---

## 七·六、共享主机 D: 的调试工具全部可用（v2.2.0）

**问题**：主机把整块 `D:\` 通过 VMware 共享文件夹共享进虚拟机。在客户机里：

- 交互会话映射成 `Z:\D\Program Files`（VMware Tools 的映射，重连/换用户后时常"不可用"）
- 直连/vmrun 会话里 `Z:` 根本不可见，只能用 UNC `\\vmware-host\Shared Folders\D\...`

桌面快捷方式当初都指向 `Z:\D\...`，`Z:` 一掉线就全部变"无法访问"；而且程序自身
记录的配置/插件/授权路径常写成 `D:\Program Files\...`，客户机里没有 D: 盘，于是
"只有部分能用"。实测这些工具本身在客户机里都能跑（运行时齐全：.NET 4.8 / VC++ 14.40
/ WebView2），坏的只是路径与快捷方式。

**一键解决**（新虚拟机也能直接套用）：

```bash
python vmctl.py tools setup          # 完整配置 + 逐个启动验证
python vmctl.py tools verify         # 只做启动验证（更快）
python vmctl.py tools list           # 只列工具
python vmctl.py tools unmap          # 撤销 D: 映射（不删工具文件）
```

`setup` 做六件事（幂等，全部走 direct 通道）：

1. **持久映射 D: 盘**：把 `\\vmware-host\Shared Folders\D` 映射成客户机 `D:`
   （路径与主机完全一致，兼容所有硬编码 `D:\...` 的程序）
2. **登录自映射**：注册 `VMMCP-MapShareD` 计划任务（AtLogOn / Highest），
   重启或换用户后自动重映射，新虚拟机开箱即用
3. **信任 UNC + 去弹窗**：把 `vmware-host` 加入受信任站点，关闭"打开文件 - 安全警告"
4. **去 MOTW**：清除所有 EXE/DLL/脚本的 `Zone.Identifier`，不再每次运行被拦
5. **生成快捷方式**：桌面建 `调试工具` 文件夹，每个工具一个带**正确目标和工作目录**的
   快捷方式；同时把桌面上旧的 `Z:\D\...` 快捷方式批量改成 `D:\...`
6. **逐个验证**：启动测试并报告可用/不可用（GUI 看是否存活，CLI 看是否正常退出）

完整报告写在客户机 `C:\ProgramData\VMMCP\tools_report.json`，并同步一份到共享盘
`D:\v\tools_report.json`；因为 vmrun 不回传子进程 stdout，`setup_tools()` 会读回这份
报告作为结构化返回值（tool_count/ok_count/failed/steps/tools），CLI 与 MCP 都能直接拿到。

可选项：`--tools <相对路径>`（默认 `Program Files`）、`--launcher <名字>`（默认 `调试工具`）、
`--no-map` / `--no-trust` / `--no-shortcuts` / `--no-verify` 跳过某步。

MCP 对应工具 `vm_setup_tools`（action=setup/verify/list/unmap，版本 2.2.0，工具 27→28，
**需重新信任 MCP 连接器**）。

> 注意：带**授权/驱动依赖**的工具（如 IDA 许可、HTTP Debugger 内核驱动）仍需在客户机里
> 单独激活；本工具解决的是"路径与启动通道"，让所有绿色工具即刻可用。

---

## 八、踩坑清单（重点，都是实际踩出来的）

### 坑 1：VNC 输入字符错乱 —— 根本原因是 KEYMAP 有 bug

`vncdotool 1.4.2` 的 `KEYMAP` 只有 77 项，而且**映射是错的**：

```python
KEYMAP['slash']       == 92        # 92 是反斜杠，不是斜杠
KEYMAP['r']           == None      # 字母全没有
KEYMAP['semicolon']   == None
KEYMAP['backslash']   == None
KEYMAP['apostrophe']  == None
```

传键名会走 `ord('semicolon')` → 直接抛异常；或者得到错字符：`:` 变 `,`、`_` 变 `-`、`|` 变 `\`。

**正确做法**（`vmcore.VM._press_char` 已实现）：
- 可打印 ASCII **一律传字符本身**，让 vncdotool 走 `ord()` 转 keysym；
- 需要 Shift 的符号拆成 `shift + 基础键`（`:` → `shift+;`，`_` → `shift+-`）；
- 大写字母拆成 `shift + 小写`；
- 只有 `enter` / `space` / `tab` / `esc` / `backspace` / `delete` / 方向键等非打印键才用键名。

验证方法：跑 `examples\demo.ps1`，里面有一行特殊字符回显，输出必须和源码**一字不差**：

```
a:b_c|d"e<f>g?h~i{j}k(l)m[n]o
```

### 坑 2：`Z:` 是网络盘，运行 `.cmd` 会弹"打开文件 - 安全警告"

在运行框敲 `Z:\D\v\r.cmd` 时，Windows 会弹：

> 打开文件 - 安全警告：我们无法确定是谁创建了此文件，是否确实要运行此文件？

**解决**：不要用 `.cmd`，直接用 `powershell -ep bypass -f Z:\D\v\r.ps1`。
`powershell.exe` 在本地磁盘，加载网络路径的 `.ps1` 不会触发这个警告。
（`r.cmd` / `a.cmd` 只留作手动双击使用。）

### 坑 3：`.ps1` 必须带 UTF-8 BOM，否则语法报错

PowerShell 5.1 读取**无 BOM 的 UTF-8** 文件时按 ANSI(GBK) 解析。
中文注释的字节会把**行尾换行吃掉**，导致下一行的 `}` 被并进注释里，报：

> 表达式或语句中包含意外的标记"}"

`r.ps1` 当时只是碰巧字节对齐才没炸，`agent.ps1` 就炸了。

**解决**：`vmcore.ensure_layout()` 发布 `.ps1` 时统一补 `EF BB BF`。
**`.cmd` 绝对不能加 BOM**，否则 cmd 首行会报 `'ï»¿@echo' 不是内部或外部命令`。

### 坑 4：`vmrun` 没有 `getState`

Workstation 版 `vmrun` 查状态只能靠 `vmrun list` 输出里有没有这个 `.vmx`。
`getState` 是 vSphere/ESXi 那边的命令，用在这里会报 `Unrecognized command`。

### 坑 5：`vmrun runProgramInGuest` 的参数传递有坑（已解决）

有凭据后这条通道最快，但有两个坑：

1. **带空格的参数会被当成一个整体传**：`cmd /c ver`、`powershell -Command foo bar`
   都解析失败并返回 rc=1；`ipconfig /all` 这种单参数正常。
   **解法**：命令经 base64(UTF-16LE) 编码后走 `powershell -EncodedCommand <单参数>`（见 `direct` 通道）。
2. **独立 session 里没有 Z: 映射**：网络盘是用户会话级的，vmrun 起的进程看不到 Z:，
   但 UNC 路径 `\\vmware-host\Shared Folders\D\v\` 可见且可写。direct 通道一律用 UNC。

### 坑 6：桌面自动化工具碰不到你的 VMware 窗口

`computer-use` 是**隔离桌面**，看不到也点不到主桌面的 VMware 窗口，别在这上面浪费时间。

### 坑 7：PowerShell 里 `curl` 是别名

`curl` 在 PS 里是 `Invoke-WebRequest` 的别名，参数会解析失败。要用 `curl.exe`。

### 坑 8：心跳文件不能和任务记录混用

一开始 `r.ps1` 每次执行也写 `heartbeat.txt`，结果"刚跑过一次任务"被主机误判成"代理在运行"。
**现在**：`r.ps1` 只写 `lastrun.txt`，`heartbeat.txt` 只有常驻代理写。

### 坑 9：执行策略

网络路径的脚本必须带 `-ExecutionPolicy Bypass`，否则报
`无法加载文件 ... 未对文件进行数字签名`。

### 坑 10：`ctrl+a` 全选不能拆成三步（已修复，务必记住）

运行框全选历史内容时，早期写法是：

```python
c.keyDown("ctrl"); c.keyPress("a"); c.keyUp("ctrl")   # 错误！
```

在 VNC 上 `keyPress("a")` 会重置修饰键状态，`ctrl` 丢失，字母 `a` 泄漏成普通输入，
命令 `powershell ...` 变成 `apowershell ...`，Windows 弹"找不到文件 apowershell"，
代理死活装不上。**正确写法**（`launch` / `launch_agent` / `key()` 均已改成这样）：

```python
c.keyPress("ctrl-a")   # vncdotool 会拆成 [ctrl, a] 同时按下
```

排查线索：`vmctl shot` 若看到错误框标题是 `apowershell` 这类"多了一个字母"，就是本坑。

### 坑 11：vncdotool 依赖没装时 status 正常但 exec 报 VNC 不可用

`status` 的 VNC 检测只用 socket 连端口，不需要 vncdotool；但 `exec` / `agent install`
走 VNC 输入必须要 `pip install vncdotool`（会自动带 Pillow/Twisted/cryptography）。
换机器后跑一遍 `python vmctl.py doctor`，第 2 项会提前告诉你依赖是否齐全。

### 坑 12：遗留弹窗（网络凭据框）会挡住所有 VNC 输入

客户机可能残留"Windows 安全性 / 请输入网络凭据"之类的模态框，Esc 关不掉，
表现为命令输入后毫无反应。用 `python vmctl.py shot` 看画面，确认后点它的"取消/确定"
按钮（`vmctl click x y`）再重试。装好常驻代理后走共享盘通道就不受弹窗影响。

### 坑 13：多通道等待不能每层的超时都给满

`direct_trigger` / 代理扫描本身是**同步**的——函数返回时任务多半已执行完、
结果已写回共享盘。若每条通道都 `wait(timeout)` 等满，direct + agent + vnc
三层叠加，最坏要等 3 倍超时才报错，调试时像"卡死"。
现改为每条通道只等一个短窗口 `settle = clamp(timeout*0.4, 8, 30)` 秒，
失败立刻降级下一条。正常路径（direct 1~2 秒）完全不受影响。

### 坑 14：同名方法被后定义覆盖 —— 静默失效，最难发现

`VM` 类里先后出现了两个 `_run_guest_script`：先写的那个"执行一段脚本文本"（`agent_autostart` 在用），
后加的"执行共享盘上的 .ps1 文件"（`relax_security`/`setup_tools` 在用）。Python 只保留后定义的，
于是 `agent autostart` 把整段 PowerShell 文本当成**文件名**去执行
（`& '\\vmware-host\Shared Folders\D\v\<脚本正文>'`），直接失效且没有任何报错
（它走 `run()`，失败只体现为"退出码非 0"）。

- 定位手法：`inspect.getsourcelines(VM._run_guest_script)` 看生效的是哪一段
- 现拆成两个名字：`_run_guest_script`（脚本文本）/ `_run_guest_file`（已有脚本文件）
- 教训：给同一个类追加同类能力时先 grep 一遍方法名，别指望 IDE 提醒

### 坑 15：登录瞬间 `Z:` 盘符不存在，自启就永远起不来

开机自启早先写的是 `-File Z:\D\v\autostart.ps1`。`Z:` 是网络盘映射，由登录后的
资源管理器建立，**登录那一刻还不存在**，Run 键执行时直接"找不到文件"，代理再也起不来，
而且只在重启后才暴露（当前会话里手动跑一切正常）。

- 自启命令改用 UNC：`\\vmware-host\Shared Folders\D\v\autostart.ps1`
- `autostart.ps1` 自己也按 `-Root` → UNC → `D:\v` → `Z:\D\v` 依次探测，轮询 180 秒；
  探测用字符串拼接而不是 `Join-Path`——盘符不存在时 `Join-Path` 会抛
  `DriveNotFoundException`，把整个循环打断
- `agent autostart-status` 会检查已注册的命令里是否还有 `Z:`，有就返回 `warning`

### 坑 16：截断保护的逃生通道自己没保护 + 前缀匹配错配

第九轮给 `vm_run`/`vm_exec` 加了大输出截断，并提示"用 `vm_result` 取全文"；
但 `vm_result` 自己直接 `json.dumps` 全文，实测 5 万字符原样返回——**逃生通道绕过了保护**，
等于把刚拦住的大输出又放回来了。同时 `result('j')` 前缀匹配时，`.done` 和 `.txt`
各自独立按 mtime 倒序取，当旧任务的 `.txt` 被重写、比新任务的 `.done` 还新时，
会把 A 的输出配上 B 的退出码（实测复现）。另外 `vm_click(x='abc')` 直接抛 `int()` 堆栈；
JSON-RPC batch 里混一条非对象消息会让整批 `handle` 抛 `AttributeError` 崩掉。

- `VM.result(job, head=0, tail=0)`：按**同一个 stem** 配对 `.done`/`.txt`（修错配），
  支持只取前/后 N 字符，返回 `total_chars`/`truncated`
- `vm_result` 输出统一走 `_clip`，新增 `head`/`tail` 参数；CLI `result --head/--tail`
- MCP 按 inputSchema 的 `type` 校验参数类型（含 bool 不是 integer 的细节），坏参数给中文提示
- `handle` 对非 dict 请求返回 `-32600`；`serve` 的 batch 逐条 try/except，坏消息隔离成单条错误

---

## 九、故障排查

**`run` 超时、`mode=vnc`、提示"已触发 N 次仍未拿到结果"**

1. `python vmctl.py shot` 看客户机画面：
   - 有"安全警告"弹窗 → 你把 launcher 改回 `.cmd` 了，见坑 2
   - 有"运行"对话框卡着 → 手动点掉，或按 Esc
   - 屏幕锁屏 → 先解锁
2. 确认 `Z:` 还在：客户机里 `Test-Path Z:\D\v`
3. 装代理一劳永逸：`python vmctl.py agent install`

**代理装不上**

`python vmctl.py agent install` 后检查 `D:\v\` 下有没有 `agent.err`，里面有完整堆栈。
也可以手动在客户机跑 `powershell -ep bypass -f Z:\D\v\agent.ps1 -Once` 看报错
（`-Once` 只扫描一次就退出，是诊断开关）。

**虚拟机关机重开后代理没了**

代理是进程，重启即消失。开机后重新 `agent install` 一次。
想彻底自动化，在客户机放一个启动快捷方式：
`shell:startup` 目录里建快捷方式，目标填
`powershell -ep bypass -w hidden -f Z:\D\v\agent.ps1`
（但要注意共享盘要先挂上，否则会失败。）

**改了 `guest\*.ps1` 没生效**

每次执行前会自动把 `guest\` 下的脚本重新发布到 `D:\v\`，只复制有变化的文件。
若怀疑没同步，直接删掉 `D:\v\r.ps1` 再执行一次即可。

---

## 十、目录结构

```
E:\虚拟机MCP\
├── README.md            本文档
├── config.json          连接配置（换虚拟机改这里）
├── vmcore.py            核心库：VNC 输入、任务投递、vmrun 电源 + v3.0 扩展方法
├── vmctl.py             命令行入口
├── vm_mcp.py            MCP 服务端（stdio，零依赖，36 个工具）
├── vmware_ext.py        v3.0 扩展后端：VMCli(实测语法) + VMwareRest(urllib) + YAML 解析
├── pyproject.toml       打包元数据（零依赖）
├── tests\test_ext.py    回归测试（unittest）
├── guest\               客户机侧脚本（唯一真源，自动发布到 D:\v\）
│   ├── r.ps1            任务执行器（扫描 in\ 执行，输出到 out\）
│   ├── agent.ps1        常驻代理（循环调用 r.ps1 + 写心跳）
│   ├── autostart.ps1    开机自启：按 UNC/D:/Z: 依次探测共享盘，就绪后拉起 agent.ps1
│   ├── r.cmd / a.cmd    手动双击用的启动器（会被安全警告拦，仅备用）
├── examples\
│   ├── demo.ps1         通道验证 + 特殊字符回显
│   ├── diag_agent.ps1   代理诊断（解析检查 + -Once 试跑）
│   └── flx_diag.ps1     FlxCore64 授权组件诊断（服务/证书/DLL/trace）
└── recv\                get 命令的默认落地目录

D:\v\                    共享盘运行时目录（自动创建）
├── in\                  待执行任务
├── run\                 执行中的任务
├── out\                 <job>.txt 输出 + <job>.done 完成标记
├── debug\               截屏与失败现场
├── heartbeat.txt        代理心跳（仅代理写）
└── lastrun.txt          最近一次执行时间
```

---

## 十一、实测记录

| 项目 | 结果 |
|---|---|
| 直连执行（direct 模式） | 1.4 秒，最快最稳，无需 VNC/代理 |
| 免键盘执行（agent 模式） | 1~2 秒 |
| VNC 触发执行（无代理无凭据） | 4~6 秒 |
| 特殊字符回显 | `a:b_c|d"e<f>g?h~i{j}k(l)m[n]o` 完全正确 |
| 一键自检 doctor | 8/8 全绿 |
| 代理开机自启 | autostart 注册/查询均正常；direct 下装代理也不走 VNC |
| 通道开关 | `--direct-only` 走直连、`--no-direct` 正确降级 agent，实测通过 |
| history / result | 回看 44 个历史任务、按前缀取完整输出，正常 |
| clean | 实测清理 48 个过期文件（88→40），保留最近 20 个任务 |
| 环境变量注入 | 覆盖 guest/vnc 密码、占位符展开，实测通过 |
| MCP 握手 / tools/list | 正常，28 个工具（server v2.2.0） |
| 共享调试工具一键配置 | `tools setup` 实测：88 工具 / 88 快捷方式 / 修复 8 旧链接 / 清 2253 MOTW，启动验证 88/88 通过；交互会话 D: 盘可见、快捷方式全部可解析 |
| MCP 工具调用 | `vm_status` / `vm_exec` / `vm_doctor` 均正常；`vm_run`/`vm_exec` 的 `no_direct`/`direct_only` 实测生效 |
| 全通道超时预算 | 模拟全通道失败：预算 3s 时 3.21s 返回（原设计叠加可达 4～5 分钟），并输出通道尝试明细 |
| 快照接口 | list/create/revert/delete 实测可用（revert/delete 预览闸门验证通过） |
| 客户机文件接口 | exists/ls/put/get/rm 全链路实测通过（含内容一致性校验） |
| 进程/网络/变量 | listProcesses(125 个)/getGuestIP/hostNetworks/checkToolsState/readVariable 实测通过 |
| 批量执行 vm_batch | 顺序模式 3 条 1.5s（单脚本一次往返）；并行模式 4 条 1.45s（一次触发、客户机批量跑）|
| wait 自适应轮询 | 结果 50ms 落盘时，wait 从 253ms（固定 250ms 轮询）降到 64ms；超时语义不变 |
| 电源状态缓存 | `power(status)` 2s TTL 缓存，连续 status/doctor 第 2 次 0ms（原每次 ~280ms），电源变更自动失效 |
| job 名并发安全 | 加随机后缀，`_new_job_name()` 并发下不再碰撞 |
| batch 并行修复 | 旧实现多线程各自建 VNC 触发 Twisted reactor 冲突 + 共享盘竞态，121s 全失败；改为"一次触发批量执行"后 1.45s 全成功 |
| 破坏性操作闸门 | 未传 confirm 时全部返回 `preview:true`，传 confirm 后实测生效 |
| HTTP 备用通道 | http test 单条 0.019s；direct 抛异常时 run() 0.27s 自动降级走 http |
| 一键调试配置 | `vmctl setup` 三步全 OK；防火墙全关、UAC=0、HTTP 在线、计划任务开机自启已验证 |
| 防护回滚 | `relax --restore` 按备份还原（备份 JSON 已验证完整） |
| 目标环境 | Windows Server 2019（TRAININGVM），VMware Workstation 26.0.1 |

## 十二、改动记录

- **2026-12-10**
  - 修复 `ctrl+a` 三步输入导致字母 `a` 泄漏、代理装不上的致命 bug（坑 10）
  - `vncdotool` 的 TripleDES 弃用告警过滤，输出干净
  - 新增 `doctor` 一键自检（CLI + MCP `vm_doctor`，可自动修代理）
  - 新增代理开机自启：`agent autostart/noautostart/autostart-status`
    + 客户机 `guest/autostart.ps1`（等共享盘就绪后拉起代理）
  - MCP 补齐 `vm_get`，工具数 10 → 12，版本升至 1.1.0
  - 新增 `examples/flx_diag.ps1`（FlxCore64 授权组件诊断脚本）
- **2026-12-11**
  - 新增 **direct 直连通道**（guest 凭据 + `-EncodedCommand`），实测 1.4 秒，
    通道优先级 direct → agent → vnc，逐级自动降级；装代理也走直连
  - 修复 `click()` 只按下不释放鼠标的 bug
  - VNC 连接增加存活探测与异步就绪等待，断线自动重建
  - agent 假死（心跳在但不干活）时自动降级 VNC 触发兜底
  - 新增 `paste` / `vm_paste`：底层 transport 直发剪贴板+ctrl-v，
    绕开 vncdotool 的 clientCutText 后 protocol 失效 bug（中文受 VNC session 限制，尽力而为）
  - doctor 增加直连通道检测（现 8 项）
  - MCP 工具数 12 → 13，版本升至 1.2.0
- **2026-12-11（第二轮）**
  - 凭据支持环境变量注入：`VM_GUEST_USER` / `VM_GUEST_PASSWORD` /
    `VM_VNC_PASSWORD` / `VM_VMX_PATH` 覆盖 config，且支持 `${ENV}` 占位符
  - 修复多通道超时叠加：每条通道只等短窗口 `settle`（坑 13），
    故障最坏等待从 3 倍超时降到约 1 倍
  - CLI `run`/`exec` 新增 `--no-direct` / `--direct-only`，`status` 显示直连状态
  - 新增 `history` / `result` / `clean` 三个命令（CLI + MCP），
    解决长期调试的历史回看与残留堆积问题；`clean` 只清过期已完成结果，
    绝不碰 `in/`、`run/`
  - MCP 工具数 13 → 16，版本升至 1.3.0
- **2026-12-11（第三轮·调试提速）**
  - `run()` 的 `timeout` 改为**所有通道共享的总预算**：每层等待前先看剩余时间，
    不足就停止降级；`direct` 单次调用封顶 60s，VNC 每次触发也受剩余预算约束，
    失败截图只在有富余时做。全通道失败从原来叠加 4～5 分钟降到约 1×timeout
  - 超时返回新增"通道尝试明细"（每条通道失败原因），排查不用再靠猜
  - `direct_only` 现在会强制尝试直连，不受 `prefer_direct=false` / `--no-direct` 抵消
  - MCP `vm_run`/`vm_exec` 补齐 `no_direct`/`direct_only` 参数，与 CLI/README 对齐；
    server 版本 1.3.0 → 1.4.0
  - `direct_available()` 增加 vmx 路径存在性检查；`doctor` 能区分
    "未配凭据 / vmrun 缺失 / vmx 路径错"三种直连故障并给出对应修复命令
  - `status --no-direct` 从"假标记"改为真实临时关闭直连，显示真实的通道选择
- **2026-12-11（第四轮·全面接口 v2.0）**
  - **新增 vmrun 原生接口四大类**，把之前没用上的能力全部暴露出来：
    - 快照：`snapshot list/create/revert/delete` + CLI `snapshot`（删快照可带子快照）
    - 客户机文件/目录：`vm_file` / CLI `gx`，exists/dir_exists/ls/put/get/rm/mkdir/rmdir/rename，
      走 vmrun guest 凭据直连（不经共享盘），可绕过共享盘通道直接操作客户机文件系统
    - 进程：`vm_process` / CLI `ps`，列出（PID/owner/命令行）/ 结束进程
    - 网络与设备：`vm_net`（客户机 IP、主机虚拟网络、Tools 状态、端口转发增删查）、
      `vm_variable`（读/写 VM 变量，scope 支持 runtimeConfig/guestEnv/guestVar）、
      `vm_device`（连接/断开虚拟设备）、`vm_pause`（暂停/继续）
  - **批量执行 `vm_batch` / CLI `batch`**：多条命令一次调用。默认拼成单脚本一次通道往返
    （3 条命令实测 1.5s，等于单条命令耗时），`parallel:true` 可并行提交；
    支持逐条输出与成功计数
  - **破坏性操作统一"确认闸门"**：revert/delete/rm/kill/pf_set/pf_del/var set/device 等
    默认只返回预览（`preview:true` + `would_do`），必须显式 `confirm:true` 才执行，
    避免调试时误操作毁掉环境
  - CLI 新增 8 个子命令；MCP 工具数 16 → 24，server 版本 1.4.0 → 2.0.0
  - 新增通用底层 `_vmrun_raw()`：统一封装 vmrun 子命令调用与 guest 凭据注入、
    超时处理、Windows 无符号返回码（4294967295）转有符号
- **2026-12-11（第五轮·并发安全加固）**
  - 修复 `_new_job_name()` 并发碰撞：时间戳毫秒后加随机后缀。
    旧实现在 batch parallel 下多个线程拿到同一 job 名，互相覆盖结果、全部失败
  - **重写 `batch` 的 `parallel` 模式**：旧实现给每个线程建独立 VM + 共享盘子目录，
    踩了两个坑——① vncdotool/Twisted 的 reactor 是进程级单例，并发连接抛
    `ReactorAlreadyRunning`；② 子目录 `D:/v/wN` 客户机 UNC 不可见，121s 全超时。
    新实现改为"全部任务先投递共享盘 → 一次 direct 触发让 r.ps1 批量执行 → 逐个读结果"，
    4 条命令 1.45s 全成功，且完全不碰多线程 VNC
  - 说明：本工具的 r.ps1 执行器天然支持一次扫描执行 in/ 下所有任务，
    "并行"的正确语义是批量投递+批量触发，而非多线程各自建连接
- **2026-12-11（第六轮·延迟与一致性）**
  - 先实测定位：`_vmrun_direct` 裸跑一次固定 1500ms 且 stdout 为空（vmrun 不回传输出），
    证实共享盘中转架构与 1.5s 执行开销都是 VMware 固有成本，代码层无法再省。
    真正可优化的是"等待"和"重复探测"。
  - `wait()` 固定 250ms 轮询 → 自适应（前 1.2s 用 20ms，之后 100ms）：
    结果 50ms 落盘时从 253ms 降到 64ms，超时语义不变
  - 修复 `no_direct` API 不一致：底层 `run()/exec()` 此前不接受该参数，只有 CLI/MCP
    层转译成 `prefer_direct`；直接调 API 会 `TypeError`。现在底层直接支持 `no_direct`，
    CLI/MCP 改为直接透传，消除陷阱
  - `power(status)` 加 2s TTL 缓存：AI 常连续调 status/doctor，第 2 次从 ~280ms 降到
    0ms；start/stop/reset/suspend 主动失效缓存，防止读到旧电源状态
  - 本轮未改工具数量与版本（仍 2.0.0 / 24 工具，内部优化），无需重新信任 MCP
- **2026-12-11（第七轮·HTTP 备用通道 + 调试机一键配置 v2.1.0）**
  - 新增**第四条执行通道 HTTP**：客户机常驻 `http_server.ps1`（PowerShell HttpListener，
    8080 + token 鉴权），宿主 `http_exec()` 用 POST 触发。关键设计：走 `@trigger@`
    让 r.ps1 扫描共享盘任务，语义与 direct 一致，**避免已 submit 任务被重复执行**
  - `run()` 降级链改为 direct → agent → **http** → vnc。http 在 vnc 之前（VNC 最易卡），
    3s 快速探活，未部署则静默跳过。direct 卡死时实测 0.27s 自动走 http 拿到结果
  - HTTP 服务用计划任务注册开机自启（SYSTEM/Highest/BootTrigger），部署到
    `C:\ProgramData\VMMCP\`，不依赖共享盘长期挂载；客户机防火墙自动放行 8080
  - 新增 `relax_security.ps1`：一键关闭防火墙/Defender/SmartScreen/UAC/IE ESC，
    原值备份到 `security_backup.json`，`--restore` 可回滚
  - 新增 `vmctl.py setup`：新调试机一键配置（取消防护 + HTTP 通道 + 代理），
    三步幂等；CLI 新增 `http`/`relax`/`setup`，MCP 新增 `vm_http`/`vm_relax_security`/
    `vm_setup_debug`，工具 24→27，版本 2.0.0→2.1.0（**需重新信任 MCP**）
  - 踩坑记录：`http://+:8080/` 需 URL ACL，改绑具体 IP；`New-ScheduledTaskAction -Argument`
    不接受数组须拼字符串；vmrun 独立 session 里 Z: 不可见须用 UNC 路径；
    `Start-Process` 在非交互 session 会随父退出，须用 WMI/计划任务造独立进程
- **2026-12-11（第八轮·共享调试工具全部可用 v2.2.0）**
  - 定位"部分能用"的真因：桌面快捷方式指向 `Z:\D\...`，而 `Z:` 映射在客户机里时有时无
    （vmrun 独立 session 里完全不可见）；工具自身记录的 `D:\Program Files\...` 路径在
    没有 D: 盘的客户机里失效。工具本身都能跑（.NET 4.8/VC++14.40/WebView2 齐全）
  - 新增 `guest/setup_tools.ps1`：持久映射共享 D: 为客户机 D: 盘 + AtLogOn 自映射任务
    （新虚拟机开箱即用）、信任 vmware-host UNC、关网络启动弹窗、清 MOTW、
    桌面生成"调试工具"快捷方式（正确工作目录）、批量修复旧 `Z:` 快捷方式、逐个启动验证
  - `setup_tools(action)` 加入 vmcore；CLI 新增 `tools` 子命令（setup/verify/list/unmap）；
    MCP 新增 `vm_setup_tools`，工具 27→28，版本 2.1.0→2.2.0（**需重新信任 MCP**）
  - 实测：88 个工具、88 个快捷方式、修复 8 个旧链接、清 2253 个 MOTW；
    启动验证 88/88 全通过。验证逻辑区分 GUI（须存活）与 CLI（正常退出算可用），
    避免把 `idat.exe`/`dnSpy.Console.exe` 等命令行工具误报为失败
  - 踩坑：vmrun 不回传子进程 stdout，脚本执行结果必须写 JSON 报告文件再取回；
    持久 `net use` 映射只在当前 logon session 生效，故须配 AtLogOn 任务保证重启后仍在
- **2026-12-11（第九轮·健壮性与一致性 v2.3.0，无新增工具）**
  - **修复 `_run_guest_script` 同名覆盖**（坑 14）：`agent autostart` / `autostart-status`
    实际早已失效；拆成 `_run_guest_script`（脚本文本）与 `_run_guest_file`（共享盘脚本文件），
    实测 `autostart-status` 恢复正常
  - **修复开机自启用 `Z:` 盘符**（坑 15）：改写为 UNC，`autostart.ps1` 增加
    `-Root`/UNC/`D:`/`Z:` 四路探测（字符串拼接替代 `Join-Path`，盘符不存在时不再抛异常中断），
    `autostart-status` 对旧 `Z:` 配置返回 `warning`。实测：UNC 可达、`D:`/`Z:` 均不存在，
    自启脚本能正确定位并拉起代理（心跳 2.2s）
  - **`power start` 少跑一次 vmrun**：第二参数按 `start→nogui`、`stop|reset|suspend→soft`
    分派；旧代码对 start 也传 `soft`，必然失败再重试，每次白花约 0.3 秒
  - **VNC 断线自动重连落地**：`_vnc_retry` 原为死代码（定义了没人调），改为 `_vnc_call(fn, ...)`，
    `key`/`click`/`screenshot` 统一走它——虚拟机重启或网络抖顿时自动重建连接重试一次
  - **MCP 大输出保护**：单条回复正文上限 18000 字符（留头 70% + 尾 20% + 省略量 + job 名），
    `vm_batch` 超长时逐条压到 1200 字符，避免几十万字符日志把客户端拖死
  - **MCP 参数校验前置**：按 inputSchema 的 `required` 统一校验，缺参返回
    "缺少必填参数：x" 而不是 `KeyError` 堆栈；`vm_net pf_*` 补 `network` 检查，
    `vm_file put/get/rename` 补 `local_path`/`new_path` 提示
  - **确认闸门默认值统一**：`guest_copy_to/from`、`guest_mkdir`、`port_forward_set`、
    `variable_write`、`device_switch` 的 `confirm` 默认由 `True` 改 `False`（默认预览），
    与文档和 MCP 语义一致；CLI/MCP 本来都显式传值，行为不变
  - 其它：`status`/`doctor` 复用 `vnc_alive()` 去掉重复 socket 探测；`ensure_layout()`
    增加 mtime+size 缓存（每次 `run()` 不再重读全部 guest 脚本）；`result()` 对 job 做
    glob 转义；新增 `vmctl --version`；配置文件缺失给友好提示；`cmd_agent` 去掉
    `__import__("time")`
  - server 版本 2.2.0 → **2.3.0**（工具数仍 28、schema 未变，一般无需重新信任）
- **2026-12-11（第十轮·输出与输入边界 v2.4.0，无新增工具）**
  - **堵上 `vm_result` 绕过截断的漏洞**（坑 16）：`vm_result` 输出统一走 `_clip`，
    不再有"取全文"的逃生通道把 5 万字符塞回 MCP；新增 `head`/`tail` 分段参数
    （VM.result / MCP / CLI 三处一致），返回带 `total_chars`/`truncated`
  - **修复 `result()` 前缀错配**（坑 16）：`.done`/`.txt` 按同一个 stem 配对，
    不再各自取最新导致"A 的输出配 B 的退出码"，实测复现后修复并回归
  - **MCP 参数类型校验**：按 inputSchema 的 `type` 前置校验（string/integer/number/
    boolean/array/object），`x='abc'`、`x=true` 这类给友好中文提示而非 `int()` 堆栈；
    特别处理 bool 是 int 子类，避免 `x=true` 被当整数 1
  - **JSON-RPC batch 健壮性**：`handle` 对非对象请求返回 `-32600`，`serve` 批量分支逐条
    try/except，一条畸形消息隔离成单条错误，不再让整批（乃至进程）崩掉
  - 其它：`params` 非 dict 时归一化为空对象；`vm_result` 去掉 `=== job:`/`=== exit:` 标记行
  - server 版本 2.3.0 → **2.4.0**（工具数仍 28，`vm_result` 新增两个可选参数，
    inputSchema 向后兼容，一般无需重新信任）

- **2026-12-11（第十一轮·AI 可用性 v2.5.0，无新增工具）**
  - **`initialize` 新增 `instructions`**（MCP 规范字段，1020 字）：一次教会 client AI 全套工作流——
    黄金路径（vm_run 单次拿结果、别重复调 vm_result）、中文用 vm_paste、
    截断用 `vm_result(tail=N)`、破坏性操作先预览再 confirm、通道自动降级无需干预。
    这是让工具"好用"的最大杠杆，AI 不必试错 28 个工具
  - **补全参数 default**：53/53 个可选参数全部写进 inputSchema（默认超时 120、
    默认只预览、默认 tcp 等），AI 看 schema 就能自描述地少传参，不用猜默认值
  - **错误提示改为工具名优先**：run 超时、agent 心跳失败、doctor 修复建议、http 未部署、
    result 找不到等提示，全部从"vmctl xxx"改成"调 vm_xxx（CLI: vmctl xxx）"，
    MCP 客户端的 AI 照着就能执行，不再看到自己跑不了的 CLI 命令；
    同时删掉过时的"Z: 是否可用"排查项（自启已改 UNC）
  - server 版本 2.4.0 → **2.5.0**（工具数仍 28、schema 仅补 default 字段，向后兼容，一般无需重新信任）

- **2026-12-12（第十二轮·代码卫生与协议严谨 v2.6.0，无新增工具）**
  - **清理文件恢复残留**：`vm_mcp.py` 里 `_clip` / `_fmt` / `_MARKER_RE` 各被重复定义 2 次、
    `_REQUIRED` 重复 2 次、`vm_file` 的 `local_path`/`new_path` 校验重复 2 次——
    都是第十一轮事故中重放编辑留下的。Python 虽只保留后定义（行为未变），但属隐患，已全部删除。
    新增习惯：重复定义扫描不只查 `def`，也查模块级 `NAME =` 常量赋值
  - **enum 前置校验**：从 inputSchema 的 `enum` 生成索引，10 个 action 类工具传错值时
    立即列出合法值（如 `vm_power(action='on')` → "可选：start, stop, reset, suspend, status"），
    少一轮"未知 xx 操作"试错
  - **修复截图空路径 bug**：schema 把 `vm_screenshot.path` 的 default 声明为 `""`，
    但 `screenshot()` 用 `is None` 判断，客户端若忠实回传 `""` 会让 `Path("")` 指向当前目录。
    改用 `if not path`，空字符串也走自动命名；已核对其余 10 个空串默认参数的下游都是 falsy 判断，无同类问题
  - **initialize 协议版本协商**：不再无条件回显客户端请求的版本（那等于假装支持未实现的协议），
    改为在 `SUPPORTED_PROTOCOLS` 列表里协商，不支持则回退 `2024-11-05`
  - **超长 stdin 行保护**：`serve` 从 `for line in sys.stdin` 改为带 `MAX_STDIN_LINE`（10MB）
    的 `readline(limit)`；超限行读到换行丢弃并回 `-32600`，防畸形超大 JSON 吃光内存。
    实测 11MB 垃圾行被丢弃后，后续 ping 仍能正常响应
  - **截断提示文案纠正**：`_clip` 原来提示"完整输出请用 vm_result(job=...)"，
    但 `vm_result` 自己也有同样上限——改成明确给 `tail=2000` / `head=2000` /
    CLI `vmctl.py result <job>` 三条路径，不再误导
  - server 版本 2.5.0 → **2.6.0**（工具数仍 28、schema 未变，纯行为修正与加固，无需重新信任）

- **2026-12-12（第十三轮·default 单一真相源 + 配置可补 v2.7.0，无新增工具）**
  - **schema default 从 config.json 动态生成**：上一轮放弃的"统一注入"这次做对了——
    不是注入静态常量（那会覆盖配置），而是启动时用 config.json 的真实值**改写 schema 的
    `default`**，再在 call_tool 入口统一注入。三方终于一致：AI 在 tools/list 看到的默认值
    = 运行时真正生效值 = config.json 配置，不再"声明一套、代码靠下游兜底另一套"。
  - 映射表 `_CONFIG_DEFAULTS`：`default_timeout` → vm_run/vm_exec/vm_batch.timeout，
    `type_delay` → vm_type.delay。新增可配置参数只需在这里加一条，无需改分发代码。
    实测：改配置为 45/0.02 后，schema default 与注入值同步变为 45/0.02；显式传参不被覆盖。
  - **`mcp_max_text` 配置项**：单条回复正文上限也可由 config.json 调节（默认 18000，
    日志场景可调大），所有引用点自动生效；config.json 补了 `_mcp说明` 解释三个可调项。
    带 `_` 前缀的说明字段会被 Config.load 过滤，不污染配置。
  - 注入顺序：必填检查 → 注入 default → 类型校验 → enum 校验；只填缺失键，
    显式传入的 `""` / `0` / `False` 都是用户意图，不覆盖。
  - server 版本 2.6.0 → **2.7.0**（工具数 28、schema 结构未变，仅 default 值改为动态生成，
    向后兼容，一般无需重新信任）

- **2026-12-12（第十四轮·参数纠错与边界兜底 v2.8.0，无新增工具）**
  - **未知参数不再静默忽略**：`additionalProperties: false` 终于落地——传错参数名立即返回
    "不认识参数"并列出该工具的合法参数，还能给相似建议
    （`noDirect` → "是不是想传 `no_direct`？"）。此前拼错的 `confirm` / `no_direct` 会被
    悄悄当默认值，AI 以为选项生效了却没生效。接口未变，只是拒绝无效输入。
  - **数字字符串温和转换**：`timeout="120"` 这类纯数字字符串自动转数值，不再报类型错；
    非数字仍给友好中文提示。减少 AI 一轮"类型不对"的返工。
  - **单条请求与 emit 双兜底**：此前只有 batch 分支包了 try/except，单条 `handle` 意外抛
    异常会直接终止 MCP 进程；现在单条也返回 `-32603`，且响应序列化失败时降级成错误响应，
    stdio 主循环不再被任何单点异常打断。
  - **截断边界修复**：`_clip` 截断点若正好落在 JSON 转义符中间（残缺的 `\` / `\"`），
    新增 `_safe_cut` 回退一个字符，避免 AI 读到半截转义；"完整原文"提示明确标注
    "主机侧 CLI"，不再暗示 MCP 客户端能自己跑 CLI。
  - 回归：doctor 8/8；MCP 端到端实测 initialize/tools/list/vm_exec/未知参数/数字串/
    畸形 JSON/batch 隔离全部通过；单条异常注入模拟确认进程不崩；三份 .py 语法检查通过。
  - server 版本 2.7.0 → **2.8.0**（工具数仍 28、schema 结构未变，纯行为修正，一般无需重新信任）

- **2026-12-12（第十四轮+·参考 vmware-mcp-master 补齐生命周期/硬件/Tools/模板 v3.0.0）**
  - 参考项目有 117 个工具但依赖 REST 服务 + mcp/httpx 库，且**没有免凭据进客户机执行**的能力；
    本工具恰好相反。此次取其长补己短，**坚持零依赖**，新增 8 个工具（28 → 36）
  - 新增 `vmware_ext.py`：VMCli + VMwareRest + vmcli YAML 解析。关键修正——
    逐一 `vmcli <module> <cmd> --help` 实测后发现参考项目的 vmcli 参数（-c/-s/-i/-e）
    在本机 17.x 全部无效，按真实位置参数重写；REST 端点按 Broadcom 官方文档
    （克隆 POST /api/vms `{name,parentId}`、电源 PUT body 为 JSON 字符串），
    已用 mock 测试锁定端点与 body，修掉"电源 body 少引号"的真实 bug
  - 多 VM 支持：`vm_list`（扫描 + vmrun + REST）/ `vm_use`（名称/文件名/目录名模糊匹配），
    只改内存 `cfg['vmx']` 不落盘；实测切换到 zabbix 机后 chipset query 返回 4 vcpu/4096MB（原机 8/8192）
  - 新增工具：`vm_capabilities` / `vm_list` / `vm_use` / `vm_lifecycle` /
    `vm_hardware`（chipset/disk/nic/share/serial/sata/nvme/vprobes/config）/ `vm_tools_ext` /
    `vm_template` / `vm_rest`；写操作统一先预览、`confirm=true` 才执行
  - CLI 新增 `caps`/`vmlist`/`vmuse`/`hw`/`lifecycle`/`toolsx`/`tpl`/`restx`；
    加 `pyproject.toml`（零依赖打包）与 `tests/test_ext.py`（11 项全过）
  - 实测：本机 vmcli Chipset query/SetMemSize、Tools Query、配置查询均通过；
    MCP 端到端（initialize/tools/list/新工具/确认闸门）通过；4 个 .py 语法检查通过
  - server 版本 2.8.0 → **3.0.0**（**需重新信任 MCP**：工具数 28 → 36）

- **2026-12-12（第十五轮·REST 真实联调 v3.0.1）**
  - 用 winpty.dll C API 驱动伪终端，成功配置 vmrest 凭据（`%USERPROFILE%\vmrest.cfg`），
    启动 vmrest 1.3.1 并对**真实服务**联调：vm list/get、power get、nic list、ip get、
    sharedfolders、vmnet、portforward 全部验证通过；MCP 下 `vm_rest` 6 个只读调用端到端通过
  - **修正 vm_update body**：Swagger spec 显示更新配置是扁平 `{"processors":8,"memory":8192}`，
    此前写成嵌套 `{"cpu":{"processors":8}}` 是错的（mock 测试自证自话未发现，真机 PUT 才暴露）；
    同步修正测试断言
  - 发现 vmrest 1.3.1 服务端缺陷：`PUT /vms/{id}` 写入后 `uiProxy.ReloadUIVMState` panic
    （exit status 5）导致连接重置，但配置实际已写入（vmcli 交叉复核 vmx 未变）；
    客户端新增对 `RemoteDisconnected`/`ConnectionResetError` 的专门提示，避免误报"服务未启动"
  - 回归：11 项测试全过、5 个 .py 语法检查通过、工具数 36/版本 3.0.0 不变（schema 未变，无需重新信任）

- **2026-12-12（第十六轮·自动拉起 / 多 VM 合并优化）**
  - **REST 自动拉起**：检测到连接失败且 `%USERPROFILE%\vmrest.cfg` 存在时，
    后台拉起 vmrest.exe（DETACHED_PROCESS 脱离父进程）、轮询等待端口就绪、重试请求一次；
    模块级状态避免重复拉起，`VMREST_NO_AUTOSTART=1` 可禁用。实测：服务未启动时调
    `vm_list` 自动拉起并返回 4 台 VM，`autostarted=true`
  - **`vm_list` 去重合并**：REST 记录改为按 vmx 路径归一化合并，不再用 `rest:id` 单列
    （同机不重复、补上 id）；实测从 2 台变为 4 台（REST 独有的 2 台加进来）
  - **`vm_use` 支持 REST VM**：去掉 source 白名单，REST 返回的真实 vmx 路径可直接切换；
    实测切到 Intouch Platform 读到 6 vcpu/12288MB
  - **401/403 凭据错误**单独提示检查 `VMREST_USERNAME/VMREST_PASSWORD`
  - **`vm_list(all)` 不再静默忽略 REST 失败**：失败时结果带 `rest_error` 且 hint 说明 REST 源未纳入
  - 测试 11 → **17 项**（新增自动拉起重试/无凭据不重试/401 提示/合并去重/
    REST 失败暴露/vm_use REST 路径）；工具数仍 36、版本 3.0.0，schema 未变，无需重新信任

- **2026-12-12（第十七轮·安全与参数传递修复）**
  - **打包凭据泄露**：`pyproject.toml` 的 package-data 原本包含真实 `config.json`
    （含客户机密码 / HTTP token），改为只打包脱敏的 `config.example.json`，
    并在配置里注明"真实 config.json 绝不打包/提交"
  - **硬件参数全量透传**：`vm_hardware` 分派里去掉 `kw = dict(args)` 死代码，
    改为把 schema 全部参数（除 group/action/confirm）透传给 `vm.hardware()`，
    schema 以后新增参数不再被硬编码白名单静默丢弃
  - **布尔字符串误判**：`vmcore._as_bool()` 统一解析布尔值；CLI 或直接调用传
    `"false"`/`"0"`/`"no"` 时不再被 `bool("false")==True` 误判为开启
    （影响 nic/share/serial/sata/nvme/vprobes 的 present/enabled 等开关）
  - **`vm_rest vm update` 零值保护**：schema 默认 0 表示"不改"而非"设为 0"，
    分发时转成 None；`vm_update` 增加 CPU/内存必须 > 0 且至少给一项的校验，
    避免发出非法请求（设 CPU=0）
  - 测试 17 → **22 项**；工具数仍 36、版本 3.0.0，schema 未变，无需重新信任 MCP

### 第五轮加固（安全 + 健壮性，schema 未变）

  - **confirm 闸门大小写绕过（安全修复）**：`vm_rest` 的破坏性动作集合原本用小写
    比较但未归一化 action，传 `DELETE`/`CLONE` 等大写形式会绕过预览直接执行删除/克隆。
    现统一 `lower()` 后再判断（`vm_lifecycle`/`vm_hardware`/`vm_tools_ext`/`vm_template`
    及 CLI `hw`/`restx` 同样处理）。传大写也会先返回预览，须 confirm=true 才执行。
  - **补齐 `config.example.json`**：打包配置与文档都引用该脱敏模板，但文件此前缺失。
    现提供完整模板（密码/token 留空、附 `_ENV` 环境变量说明），首次使用可复制为 config.json。
  - **能力探测不再误拉起服务**：`vm_capabilities` 传 `autostart=False`，vmrest 未启动时
    立即返回而非阻塞 6 秒等待自动拉起；业务调用仍保留自动拉起能力。
  - **`vm_list` 扫描深度限制**：原注释写"深度 3"但代码用 `rglob` 全深度递归，大盘上会
    走进快照/备份目录拖慢查询、捞到陈旧 vmx 副本。改为 `os.walk` + 深度剪枝。
  - **MCP stdio 断开不再刷栈**：客户端提前关闭管道时，`emit()` 捕获 BrokenPipe/OSError
    并干净退出；`main()` 兜底重定向 stdout 到 devnull，消除退出时的 "Exception ignored"。
  - 测试 22 → **28 项**（新增 6 项加固回归）；工具数仍 36、版本 3.0.0，schema 未变，无需重新信任 MCP

### 第六轮加固（JSON-RPC 协议合规 + 参数边界）

  - **通知语义合规**：JSON-RPC 2.0 规定任何不带 `id` 的请求都是通知、服务端不得回应。
    此前只有 `notifications/` 前缀的被静默，无 id 的 `tools/list` 会错误回一个 `id:null`
    响应（严格客户端会判协议违规）。现改为 `id` 字段不存在即返回 None；显式 `"id":null`
    仍按请求正常回应。
  - **name 类型校验**：`tools/call` 的 name 传 list/dict 时，`_REQUIRED.get(name)` 抛
    `unhashable type` 并把 traceback 泄漏给客户端（已实测复现）。现在分发前校验 name
    是非空字符串，返回友好错误。
  - **负数参数拦截**：计数/序号/坐标/超时类参数（limit/head/tail/index/port/pid/count/
    timeout 等）传负数曾被静默接受——`vm_history(limit=-1)` 实际返回全部 380 条
    （Python 负切片语义）。现统一前置校验，负数给出明确提示。
  - **mcp_max_text 边界**：配置为负数会让 `_clip` 算出负 head/tail，产生"省略 100/共 100
    字符"却仍残留正文的畸形输出。现配置注入与 `_clip` 都加 200 下限；顺手修正
    `_safe_cut` 回退转义符后省略计数差 1 的问题。
  - **guest 脚本退出码勘查（未改）**：`r.ps1`/`http_server.ps1` 里 `if (-not $?)`
    跟在管道后，检查的是 Out-File/Out-String 而非脚本本身，理论上会漏报非终止错误。
    但实测 `-ErrorAction SilentlyContinue` 同样会递增 `$Error.Count`，改用错误计数会把
    大量正常诊断脚本误判为失败——属行为回归，故保持原语义不动，仅记录。
  - 测试 28 → **33 项**（新增 5 项协议/边界回归）；工具数仍 36、版本 3.0.0，schema 未变

### 第七轮加固（路径穿越安全 + 错误输出）

  - **put/submit 路径穿越（安全修复）**：实测 `vm_put(name='../escaped.txt')` 会把主机文件
    写到共享 in/ 目录之外；`VM.submit(name=...)` 同样可穿越。新增 `VM._safe_child_name()`
    统一校验——拒绝绝对路径、正斜杠/反斜杠、盘符与冒号（NTFS 备用数据流）、`..`、
    NUL 等控制字符，只放行单个文件名。`put` 与 `submit` 均接入。
  - **业务错误不再泄漏堆栈**：`call_tool` 兜底原对所有异常都拼 `traceback.format_exc`，
    导致 VMError（文件不存在/参数非法等预期错误）也把内部路径和堆栈返回给 AI。现单独
    捕获 VMError 只返回消息；仅真意外异常附堆栈。
  - **batch 逐条退出码勘查（未改）**：顺序 batch 的单条结果继承整体脚本 exit_code，
    中间命令失败但末尾成功时会被标 ok=True。修它需改 guest 脚本的 `$?` 捕获时机，
    属行为变更、风险大于收益，保持不动并记录。
  - 测试 33 → **37 项**（新增 4 项安全/错误输出回归）；工具数仍 36、版本 3.0.0，schema 未变

### 第八轮加固（REST 幂等性 + 原子投递 + 注入防护）

  - **写操作不再盲目重试（幂等性）**：`VMwareRest.request()` 原对 TimeoutError/URLError
    一律自动拉起并重试。实测 `POST /api/vms`（克隆）在服务端已处理、仅响应超时时会
    再发一次，克隆出两台 VM。现只有 GET/HEAD/OPTIONS，或能确定请求根本没送达
    （连接被拒/DNS 失败）时才重试；写操作结果未知时返回 `retry_skipped` 和明确提示，
    要求先 query/list 核实实际状态。连接重置的旧有提示保留。
  - **submit 原子投递**：`VM.submit()` 原来直接写 `in/<job>.ps1`，而客户机 `agent.ps1`
    每 2 秒扫描 `in/*.ps1` 并立即搬走执行——大脚本写到一半就可能被拾取，执行到半截
    报语法错误。现先写同目录 `.tmp`，再 `os.replace` 原子发布；写入失败时清理临时文件。
  - **REST 路径 / ID 注入防护**：`vm_id` 原样拼进 URL，传 `1/../network` 可改变实际
    请求端点。新增 `VMwareRest.request()` 路径校验（拒绝 `?`、`#`、`\`、`.`/`..` 段）
    与 `VM._safe_rest_id()` 资源 ID 校验（在文件名规则之外再挡 URL 元字符）。
  - **result 任务前缀校验**：`result('../secret')` 曾 glob 到 out/ 之外的文件，再拼回
    out/ 读不到内容却返回一个假 job，误导排查。现复用文件名校验，只接受简单前缀。
  - 测试 37 → **45 项**（新增 8 项回归）；工具数仍 36、版本 3.0.0，schema 未变

### 第九轮加固（报告新鲜度 + 脚本转义 + batch 中止）

  - **setup_tools 不再读旧报告**：`tools_report.json` 是共享盘上的固定文件，原实现每次
    执行后无条件回读它——`verify`/`list`/`unmap` 或执行失败的调用会拿到上一次 setup 的
    `tool_count`/`verified`，看起来像本次成功。现记录执行前的 mtime，只有报告在本次
    执行中被更新才采用；否则返回 `stale_report=true` 且不采用旧统计。
  - **PowerShell 字面量转义**：`tools_relative`/`launcher_name` 以及 autostart 的路径值
    原来用 `'...'` 直接拼进脚本，值里含单引号会截断脚本甚至注入。新增 `VM._ps_literal()`
    统一把内部单引号翻倍。
  - **batch stop_on_error 真正生效**：旧实现只是把结果砍成 `results[:1]`，第一条成功、
    后面失败时用户看不到失败命令的任何输出。现在生成脚本在每条命令后加
    `if (-not $?) { throw '__VM_BATCH_STOP__' }`（PowerShell 5.1 实测 throw 会传播到
    r.ps1 的 catch 并记为 exit=1），主机按最后一个输出标记定位失败命令，保留到它为止、
    把已通过的前序命令标回成功。通道层失败（非命令失败）则保留全部输出便于定位。
  - 测试 45 → **51 项**（新增 6 项回归）；工具数仍 36、版本 3.0.0，schema 未变

### 第十轮加固（HTTP 通道凭据与配置校验）

  - **HTTP token 不再回给客户端**：`vm_http(action='status')` 原来把 `http_config()` 的
    全部字段（含明文 `token`）合并进 MCP 响应；`http_install()` 返回的 `config` 同样含
    token。现在两者都移除 `token`，只给 `token_set` 布尔值；CLI 输出也脱敏并提示凭据
    在 config.json。客户机安装脚本仍能从共享盘的 http_config.json 读到真实 token。
  - **HTTP 配置错误友好化**：`port`/`timeout` 原来是裸 `int()`/`float()`，用户改错配置
    会抛 ValueError 并被当成意外异常回堆栈。现校验范围（port 1~65535、timeout>0）并抛
    VMError，返回一行可读提示。
  - **http_config.json 原子写入**：客户机安装脚本会读这个文件，改为复用原子发布助手，
    避免读到写了一半的 token；`submit` 也统一复用同一助手。
  - 测试 51 → **55 项**（新增 4 项回归）；工具数仍 36、版本 3.0.0，schema 未变

### 第十一轮加固（默认值一致性、清理闸门、脚本原子发布）

  - **配置默认值先校验再注入**：`apply_config_defaults()` 原先把 config.json 的值原样写进
    tools/list 的 default；实测 `default_timeout=-5` / `type_delay='fast'` 会被注入成
    -5 和 "fast"，AI 明明没传参却收到"参数需要数字/不能为负"。现在按 schema 类型、
    非负规则与有限数值校验，非法值只打印提示并保留原默认值。
  - **vm_clean 删除前需确认**：该工具会真正删除 out/ 下的结果文件，却没有闸门；
    `hours=0, keep=0` 可一次删光所有排查证据。新增 `confirm` 参数（默认 false），
    非 dry_run 且未确认只返回预览；`dry_run=true` 仍可直接列清单。
  - **guest 脚本原子发布**：`ensure_layout()` 原来直接覆盖共享盘上的 r.ps1/agent.ps1，
    客户机 agent 或 HTTP @trigger@ 可能恰好执行到写了一半的脚本。改为同目录临时文件 +
    os.replace 原子发布；`_write_text_atomic` 也统一改为复用 bytes 版，避免两套实现漂移。
  - 测试 55 → **58 项**（新增 3 项回归）；工具数仍 36、版本 3.0.0。
    `vm_clean` 新增可选 `confirm` 参数（向后兼容，旧调用只会多收到一条预览，
    建议客户端刷新 tools/list 缓存）。

### 第十二轮加固（超时与配置错误不再抛栈）

  - **`_vmrun` 超时统一处理**：`VM._vmrun()` 原来直接调用 `subprocess.run()` 且不捕获
    `TimeoutExpired`；vmrun 卡死时 `vm_list` / 电源操作 / 克隆会把异常抛到 MCP 兜底，
    变成一屏 traceback。现与 `_vmrun_raw()` 一致返回 `rc=-1` 和可读提示。
  - **畸形 config.json 友好报错**：`Config.load()` 原来用裸 `json.loads()` 且不校验根类型，
    配置写成数组或语法写错会得到 `AttributeError` / `JSONDecodeError`，在 CLI/MCP 启动阶段
    直接刷栈。现统一抛 `VMError`，明确给出文件路径和错误原因。
  - **CLI 数值参数补齐非负校验**：MCP 侧已拦住 `limit` / `head` / `tail` / `timeout` 等负数，
    CLI 却仍接受 `vmctl history -n -1`、`vmctl clean --hours -1`，会触发负切片等意外行为。
    现 `vmctl.main()` 解析后统一校验，负数直接报错退出。
  - 测试 58 → **61 项**（新增 3 项回归）；工具数仍 36、版本 3.0.0，schema 未变。

### 第十三轮加固（配置原值与批量执行边界）

  - **环境变量值不再二次展开**：`Config.load()` 原先把 `VM_GUEST_PASSWORD` 等环境变量
    注入配置后，又对整份配置做 `${ENV}` 展开。实测 `pw-${X}` 会被改成 `pw-EXPANDED`，
    密码里含 `${...}` 就被悄悄改掉。现改为先展开 config.json 的占位符，再原样覆盖环境变量值。
  - **并行 batch 遵守总超时**：`batch(parallel=True)` 原来对每条任务各等 `settle` 秒，
    N 条最坏等 `N × settle`，与 run() 的"总预算"语义不一致。现共用同一个 deadline，
    剩余预算不足立即把后续任务标为超时，不再无限延长。
  - **batch 分隔标记随机化**：顺序 batch 原用固定 `__VM_BATCH_SPLIT_9F3A__`，
    用户脚本原样输出这行就会被误当分隔、导致结果错位。现每批用随机标记，
    `stop_on_error` 的中止哨兵同样随机。
  - 测试 61 → **64 项**（新增 3 项回归）；工具数仍 36、版本 3.0.0，schema 未变。

- 第十四轮优化（用户"再优化一下"）：审计文件读取边界、YAML 解析、历史日志摘要。
  - **result head/tail 重叠**：`head=8,tail=8` 但全文只有 10 字符时，旧实现把中间段
    重复输出（`ABCDEFGH` + `CDEFGHIJ`），且因拼接后比原文长误报 `truncated=False`。
    现在 head+tail 覆盖全文就直接返回全文；截断标志按是否真正省略计算。
  - **YAML 前导零失真**：vmcli query 输出的 `count: 007` 被 `_scalar` 转成 `7`，
    版本号、盘号等标识符丢信息。现在只有无前导零的整数（`0` / `123` / `-5`）
    才转 int，其余保留字符串；小数同理。
  - **history 大日志内存**：原来对每条任务 `read_text()` 全文再取前两行，几十万字符
    的日志批量回看会累积占用。现在流式只读到前两行正文就停。
  - 测试 64 → **68 项**（新增 4 项回归）；工具数仍 36、版本 3.0.0，schema 未变。

- 第十五轮优化（用户"再优化一下"）：审计 REST 路径参数的 URL 分段注入。
  - **folder_id / vmnet / protocol 未校验**：`rest_action` 原先只校验 `vm_id`，其余
    三个直接拼进 URL。实测 `folder_id='a/b'` 命中 `DELETE /vms/vm-1/sharedfolders/a/b`，
    `vmnet='vmnet8/x'` 命中 `PUT /vmnet/vmnet8/x/portforward/...`，`protocol='tcp/x'`
    多出一段，可改变实际请求端点。现在 `vm_id`/`folder_id`/`vmnet` 统一走
    `_safe_rest_id`（拦 `/`、`..`、`?`、`#`、`%`、`*` 与控制字符），`protocol` 限定
    tcp/udp 并转小写。修复点在 `rest_action` 入口，MCP 与 CLI 两条路同时覆盖。
  - 测试 68 → **72 项**（新增 4 项回归）；工具数仍 36、版本 3.0.0，schema 未变。

- 第十六轮优化（用户"再优化一下"）：审计硬件设置数值参数的合法性。
  - **CPU/内存/磁盘容量接受 0/负数**：`vm_hardware` 的 chipset cpu/memory/cores/threads
    与 disk create/extend 直接 `int()` 透传给 vmcli。schema 里这些参数 default=0 只是
    "未提供"哨兵，但 MCP 非负校验只拦负数、0 会通过；CLI 同样。实测 `count=0`/
    `count=-4`/`size_mb=0` 都生成了非法的 `SetVCpuCount 0` 等命令。现在在 `VM.hardware()`
    共用入口对这 6 个 action 校验数值 > 0（非数字、None 也拒绝），参数错误优先于
    vmcli 探测；`disk_type=0` 合法不受影响，query 类无数值参数不校验。MCP/CLI 同时覆盖。
  - 测试 72 → **75 项**（新增 3 项回归）；工具数仍 36、版本 3.0.0，schema 未变。

- 第十七轮优化（用户"再优化一下"）：审计破坏性操作参数与数值上限。
  - **delay/timeout 无上限**：`vm_type` 的 delay 走 `time.sleep(delay)` 每字符调用，
    timeout 走 wait 轮询 deadline。运行时校验原本只拦负数，传 `delay=1e9` 会让
    MCP 进程 sleep 到永久、`timeout=1e9` 让等待永不超时。现加数值上限
    （delay≤10s、timeout≤3600s），MCP 运行时校验、配置默认值注入、CLI 三处同时生效。
    勘查确认：生命周期/快照/模板的 dest/name/snapshot 参数经 vmrun 参数列表传递
    （shell=False）且 MCP 层有 enum/非空校验，无注入面；`vm_snapshot` 的 action
    未做大小写归一化属一致性瑕疵（无安全影响），本轮未动。
  - 测试 75 → **79 项**（新增 4 项回归）；工具数仍 36、版本 3.0.0，schema 未变。

- 第十八轮优化（用户"再优化一下"）：审计直连超时、结果配对与端口边界。
  - **直连通道超时不再抛栈**：`VM._vmrun_direct()` 的 `subprocess.run(timeout=...)` 原来不捕获
    `TimeoutExpired`，客户机 PowerShell 卡在弹窗/脚本里时会把异常抛给 MCP 兜底刷一屏堆栈。
    现与 `_vmrun` / `_vmrun_raw` 对齐，返回 `rc=-1` 和可读提示；同时兜住 `OSError`，
    提示里不含 `-gp` 凭据。
  - **`vm_result` 优先精确 job 与已完成结果**：旧实现按 mtime 取最新 `.done`/`.txt` 的 stem，
    `result('j1')` 可能被更新的 `j10` 抢走；新提交的 `jB.txt`（尚无 `.done`）也会盖掉
    已完成的 `jA`。现先按完整 job 名精确匹配，再优先选有 `.done` 的 stem，并在返回中新增
    `complete` 标志；只有半成品 `.txt` 时明确 `exit_code=null / complete=false`。
  - **端口 1~65535 统一收口**：`host_port/guest_port/port` 原来只拦负数，`0`（schema 的
    "未提供"哨兵）和 `70000` 都能下发到 vmrun/vmrest，生成无效转发规则或 URL。
    新增 `VM._safe_port()` 与 REST 侧端口校验，MCP 运行时、CLI 与共用业务入口三处同时生效；
    `protocol` 也在 vmrun 端口转发入口归一化为 tcp/udp。
  - **全新 clone 也能跑测试**：子进程测试原先依赖项目目录里的真实 `config.json`，
    GitHub 仓库按安全约定不含该文件，clone 后直接 `python -m unittest discover -s tests`
    会有 4 error / 1 failure。现 `vm_mcp` 支持 `VM_MCP_CONFIG` 指定替代配置，测试用
    `config.example.json` 的临时副本启动子进程；真机配置与凭据完全不参与测试。
  - 测试 79 → **88 项**（新增 9 项回归）；工具数仍 36、版本 3.0.0。
    `vm_result` 返回新增 `complete` 字段（向后兼容，旧客户端忽略即可）。
    本轮已同步推送到 GitHub `TaoRan-cloud/vmware-mcp-toolkit`。

- 第十九轮优化（用户"再优化一下"）：审计共用入口数值边界与被静默忽略的选项。
  - **负切片/未来截止时间**：MCP/CLI 虽拦负数，直接调 core 时 `history(-1)` 会变成
    "除最后一条外全部"，`result(head=-2)` 会返回"除末尾两字符外全部"却标记已截断，
    `clean(hours=-1)` 会把截止时间算到未来从而清光近期结果。新增 `VM._nonneg()`
    在 `history/result/clean/guest_kill` 入口统一校验，拒绝负数、NaN、无穷与
    `1.9` 这类小数计数；校验先于任何删除动作。
  - **batch 冲突选项不再静默忽略**：`parallel=true` 会先投递全部任务再统一触发，
    无法做到"首个失败即停"。以前同时传 `stop_on_error=true` 时该选项被无声丢弃；
    现在直接返回明确错误，引导改用顺序 batch。
  - **VMREST_PORT 无效值不再刷栈**：原来 `int("abc")` 抛 ValueError 到 MCP 兜底，
    `70000` 则拼出非法 URL。新增 `safe_rest_port()` 校验 1~65535，`VM.rest()` 把
    配置错误转成 VMError，客户端只收到一行可读提示。
  - 测试 88 → **95 项**（新增 7 项回归）；工具数仍 36、版本 3.0.0，schema 未变。
    本轮已同步推送到 GitHub，远端 HEAD `1461755`。

- 第二十轮优化（用户"再优化一下"）：审计 JSON-RPC 批次语义、REST 响应解析与工具覆盖差。
  - **通知批次不再回 `null`**：JSON-RPC 2.0 规定全为通知的批次必须完全静默，空数组是非法
    请求。旧实现两者都写出一行 `null`，严格客户端会判定协议违规；现在通知批次零输出，
    空数组返回 `-32600`。
  - **REST 200 + 非 JSON 正文不再是"服务未启动"**：代理拦截页或旧版纯文本响应会让
    `json.loads` 落进通用异常分支，触发自动拉起并给出误导提示。现在保留 `ok=true`，
    附 `non_json/raw` 供排查，且不重复发请求。
  - **vmcli 启动失败给可读提示**：`PermissionError` 等 `OSError` 不再把 traceback 回给
    MCP 客户端。
  - **`vm_batch` 暴露 `stop_on_error`**：CLI 早有 `--stop-on-error`，MCP 却把它当未知参数
    拒绝。现补进 schema 并透传；与 `parallel=true` 的冲突仍由共用入口明确拒绝。
  - 测试 95 → **100 项**（新增 5 项回归）；工具数仍 36、版本 3.0.0，
    `vm_batch` 新增可选参数（向后兼容，客户端刷新 tools/list 后可见）。
    本轮已同步推送到 GitHub，远端 HEAD `05ee581`。

- 第二十一轮优化（用户"再优化一下"）：审计外部程序路径探测与 CLI 命令切分。
  - **`VMRUN_PATH` 真正生效**：`vmcore` 原先把 vmrun 路径写死在默认安装目录，VMware 装在
    自定义位置或只加入 PATH 时会被误判为"未安装"，直连通道白白禁用；而 `vmware_ext`
    的文档又承诺支持 `VMRUN_PATH`。现统一为 `VMRUN_PATH > 默认目录 > PATH` 探测，
    doctor 报告也显示实际解析到的路径。
  - **`vmctl batch` 不再拆碎引号内容**：分号切分现在跳过单/双引号内和反引号转义的分号，
    `vmctl batch "Write-Output 'a;b'; whoami"` 不会再变成四条残缺命令。
  - 测试 100 → **106 项**（新增 6 项回归）；工具数仍 36、版本 3.0.0，schema 未变。
    本轮已同步推送到 GitHub，远端 HEAD `64fabf1`。

- 第二十二轮优化（用户"再优化一下"）：审计 HTTP 安装脚本与清理器的运行中任务保护。
  - **HTTP 安装遵守自定义共享路径**：`guest/http_install.ps1` 原先把 `@trigger@` 用的
    r.ps1 路径硬编码为默认共享目录，改过 `guest_root_unc` 时会找不到执行器。
    主机侧现在把实际 `guest_root_unc\r.ps1` 随 `http_config.json` 下发，脚本优先读取该字段，
    旧配置仍回退默认值；同时给计划任务的 `-Token/-BindIP` 参数补上引号，
    含空格的 token 不会再被拆碎。
  - **`vm_clean` 不再删除正在执行的任务输出**：孤儿 `.txt` 若对应 `run/<job>.ps1`
    仍在（任务执行中、尚未写 `.done`），现在跳过；此前 `hours=0` 或长任务场景可能删掉
    正在追加的日志，导致客户机写入失败。
  - 测试 106 → **108 项**（新增 2 项回归）；工具数仍 36、版本 3.0.0，schema 未变。

- 第二十三轮优化（用户"再优化一下"）：补齐 core 层数值校验与 MCP 清单的差异。
  - `disk_type` 在 CLI 有非负校验，MCP 通用清单和 `VM.hardware()` 共用入口却漏掉，
    `-1` 会被下发给 vmcli；现两处同时拒绝。
  - `vm_rest(nic/delete)` 的 `index="abc"` 等在共用入口直接 `int()`，会回 traceback；
    现走统一 `_nonneg()` 校验。
  - `_safe_port(True)` 这类布尔值不再被 `int()` 静默当成端口 1。
  - 测试 108 → **112 项**（新增 4 项回归）；工具数仍 36、版本 3.0.0，schema 未变。
    第 22、23 轮代码已同步推送到 GitHub，远端代码 HEAD `b028670`
    （本地代理返回 502 时绕过代理推送成功；仅 README 的同步提交因网络中断暂未推上去）。

- 第二十四轮优化（用户"再优化一下"）：确认闸门的字符串语义。
  - `VM._require_confirm()` 原先只看 `if confirm`，直接调用 core 时传
    `confirm="false"` 会因 Python 真值规则被当成已确认，删除/回滚等破坏性操作
    会在用户明确拒绝时执行。现统一走 `_as_bool()`：`false/0/no/off/空` 都只预览，
    `true/1/yes` 才放行；MCP 布尔参数与 CLI 开关行为不变。
  - 测试 112 → **115 项**（新增 3 项回归）；工具数仍 36、版本 3.0.0，schema 未变。
    第 22–24 轮代码与文档已同步推送，远端 HEAD `d94c742`。

- 第二十五轮优化（用户"再优化一下"）：统一非有限数值边界，并保护同名任务。
  - Python 的 `json.loads` 默认接受 `NaN` / `Infinity` / `-Infinity`（非标准 JSON）。
    这些值此前能穿过 MCP 参数校验：`timeout=NaN` 让等待预算失效，`delay=NaN`
    会让 `time.sleep` 抛栈，CLI `--timeout nan` 同样被 `argparse` 接受。现在 MCP 协议层、
    `call_tool` 参数层、CLI 解析层、配置文件加载层统一拒绝非标准常量与非有限数值；
    `VM.run()` / `VM.type_text()` 等 core 入口也补齐有限性校验。
  - `submit()` 显式复用仍在 `in/` 排队或 `run/` 执行的同名 job 时，原先会删除旧结果并
    覆盖脚本，运行中的任务随后仍会写回同名 `.txt/.done`，导致结果串任务。现直接拒绝，
    要求换名或等结果落盘；正常自动生成的随机 job 名不受影响。
  - 测试 115 → **121 项**（新增 6 项回归）；工具数仍 36、版本 3.0.0，schema 未变。

- 第二十六轮优化（用户"再优化一下"）：审计协议参数形态与 HTTP 配置。
  - `params` 传数组或字符串此前会被静默改成 `{}`，AI 以为自己传的参数生效了，
    实际工具全走默认值；现在明确返回 `-32602`，提示 `params 必须是对象`。
  - `http.path` 手改漏掉前导斜杠时会拼出 `http://host:8080vmmcp/` 这种无效 URL，
    探活失败又难定位；现在自动补 `/`，非字符串配置直接给 VMError。
  - 测试 121 → **123 项**（新增 2 项回归）；工具数仍 36、版本 3.0.0，schema 未变。
    第 25、26 轮已通过 GitHub REST 接口同步，远端 HEAD `7fe4f8e`（本地 git push 受 TLS 阻断）。
