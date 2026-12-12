# -*- coding: utf-8 -*-
r"""
mcp_stdio_bridge.py — 在客户机内把「stdio 型 MCP server」暴露成 TCP 服务。

背景：x64dbg-mcp 是 stdio 协议（客户端 spawn 进程，通过 stdin/stdout 交换
换行分隔的 JSON-RPC），不像 IDA Nexus 那样自带 HTTP 监听。宿主机无法直接
spawn 客户机里的进程，因此需要本桥接器：

   宿主机 MCP 客户端 ──TCP──> [本桥接器] ──spawn+stdio──> python -m mcp_server.server
                                                          └─命名管道─> x64dbg 插件

实现要点（零第三方依赖，仅标准库）：
  * 监听 bind_ip:listen_port（默认 0.0.0.0:25132）。
  * 每个 TCP 连接 spawn 一个独立子进程，避免多客户端互相串流。
  * 双向线程透传字节流：socket.recv -> 子进程 stdin；子进程 stdout -> socket.send。
  * 子进程 stderr 重定向到日志文件，不混入 stdout（stdout 是 MCP 协议通道）。
  * 子进程环境变量可覆盖（如 X64DBG_PIPE_NAME 选 x64/x32 管道）。

两种 spawn 模式：
  * module 模式（默认，供 x64dbg Python server）：
        python mcp_stdio_bridge.py --listen-port 25132 \
            --python C:\Python312\python.exe --module mcp_server.server --bind-ip 0.0.0.0
  * command 模式（供独立 exe 型 MCP server，如 HTTPDebuggerMcp.exe）：
        python mcp_stdio_bridge.py --listen-port 25133 \
            --command "D:\Program Files\HTTP Debugger\HTTPDebuggerMcp.exe" --bind-ip 0.0.0.0
    command 模式下 --python/--module 被忽略；--cmd-arg 可重复传入带空格的参数。

由宿主机 `vmctl mcpbridge start --bridge` 自动部署并后台拉起。
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import threading
import time

DEFAULT_LISTEN_PORT = 25132
DEFAULT_MODULE = "mcp_server.server"
# 连接关闭后的收束超时：避免卡死的子进程让 handle 线程永久挂起。
_CLIENT_JOIN_TIMEOUT = 30.0
_EXIT_GRACE_TIMEOUT = 5.0


def _pump(src, dst, tag: str, log, line_mode: bool = False):
    """把 src 读到的字节原样写入 dst，直到 EOF 或错误。

    line_mode=True 时用 readline() 读子进程 stdout：BufferedReader.read(n)
    在管道上会阻塞到读满 n 字节，而 MCP 响应远小于 n，会永久卡住。MCP over
    stdio 是换行分隔的 JSON-RPC，readline() 能读到一条完整消息立即转发。
    """
    try:
        while True:
            if hasattr(src, "recv"):
                data = src.recv(65536)          # socket 侧：收多少转多少
            elif line_mode:
                line = src.readline()           # 子进程 stdout：按行读
                data = line
            else:
                data = src.read(1)              # 子进程 stdin 侧不用本分支
            if not data:
                break
            if hasattr(dst, "sendall"):
                dst.sendall(data)
            else:
                dst.write(data)
                dst.flush()
    except Exception as e:  # noqa: BLE001 - 桥接器需要吞掉所有异常避免线程崩
        log(f"[{tag}] pump error: {type(e).__name__}: {e}")
    finally:
        # 半关闭写端，让对端看到 EOF
        try:
            if hasattr(dst, "shutdown"):
                dst.shutdown(socket.SHUT_WR)
            elif hasattr(dst, "close"):
                dst.close()
        except Exception:
            pass


def serve(listen_port: int, bind_ip: str, python_exe: str, module: str,
          extra_env: dict, log_file: str | None, max_clients: int = 32,
          command: str | None = None, command_args: list | None = None) -> None:
    def log(msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}"
        try:
            print(line, flush=True)
        except Exception:
            pass
        if log_file:
            try:
                with open(log_file, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    # command 模式：spawn 任意可执行文件（如 HTTPDebuggerMcp.exe），直接透传 stdio。
    # module 模式（默认）：spawn `python -u -m module`，供 x64dbg 等 Python 型 server 用。
    if command:
        child_argv = [command] + list(command_args or [])
        desc = " ".join(child_argv)
    else:
        child_argv = [python_exe, "-u", "-m", module]
        desc = f"{python_exe} -m {module}"

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind_ip, listen_port))
    srv.listen(max_clients)
    log(f"LISTENING {bind_ip}:{listen_port} -> spawn {desc}")

    def handle(client: socket.socket) -> None:
        proc = None
        stderr_f = None
        try:
            env = os.environ.copy()
            env.update(extra_env)
            # PYTHONUNBUFFERED 确保子进程 stdout 立即刷出，避免 JSON-RPC 延迟。
            env["PYTHONUNBUFFERED"] = "1"
            # stderr 文件对象必须显式持有并在 finally 关闭：每次 TCP 连接都会新建，
            # 若只依赖 GC，长跑+多连接会持续累积 fd，最终耗尽句柄。
            if log_file:
                stderr_f = open(log_file, "a", encoding="utf-8")
            proc = subprocess.Popen(
                child_argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_f if stderr_f else subprocess.DEVNULL,
                env=env,
            )
            t1 = threading.Thread(target=_pump, args=(client, proc.stdin, "c->s", log), daemon=True)
            t2 = threading.Thread(target=_pump, args=(proc.stdout, client, "s->c", log, True), daemon=True)
            t1.start()
            t2.start()
            # 客户端断开后 t1 先结束；正常路径子进程读到 stdin EOF 会自行退出，
            # t2 随之结束。但如果子进程卡死不响应 EOF，t2.join() 会永久阻塞，
            # 使 finally 里的 terminate 永不执行。用有限超时兜底：超时后终止子进程，
            # stdout 随进程退出而 EOF，t2 自然收束。
            t1.join(timeout=_CLIENT_JOIN_TIMEOUT)
            if proc and proc.poll() is None:
                # c->s 已结束但进程仍在，给 s->c 一点时间收尾再终止。
                t2.join(timeout=_EXIT_GRACE_TIMEOUT)
            else:
                t2.join(timeout=_CLIENT_JOIN_TIMEOUT)
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=3)
            t1.join(timeout=1)
            t2.join(timeout=1)
        except Exception as e:  # noqa: BLE001
            log(f"handle error: {type(e).__name__}: {e}")
        finally:
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
            for f in (proc.stdin if proc else None, proc.stdout if proc else None, stderr_f):
                try:
                    if f is not None and f is not subprocess.DEVNULL:
                        f.close()
                except Exception:
                    pass
            try:
                client.close()
            except Exception:
                pass

    try:
        while True:
            client, _ = srv.accept()
            threading.Thread(target=handle, args=(client,), daemon=True).start()
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="stdio MCP -> TCP bridge (guest side)")
    ap.add_argument("--listen-port", type=int, default=DEFAULT_LISTEN_PORT)
    ap.add_argument("--bind-ip", default="0.0.0.0")
    ap.add_argument("--python", default=sys.executable,
                    help="python.exe used to spawn the MCP server")
    ap.add_argument("--module", default=DEFAULT_MODULE)
    ap.add_argument("--command", default="",
                    help="spawn an arbitrary executable over stdio (e.g. HTTPDebuggerMcp.exe); "
                         "when set, --python/--module are ignored")
    ap.add_argument("--cmd-arg", action="append", default=[],
                    help="argument passed to --command, repeatable; use for args with spaces")
    ap.add_argument("--log-file", default="")
    ap.add_argument("--env", action="append", default=[],
                    help="extra env var KEY=VALUE, repeatable")
    args = ap.parse_args()

    if not 1 <= args.listen_port <= 65535:
        print(f"invalid --listen-port: {args.listen_port}", file=sys.stderr)
        return 2

    extra_env = {}
    for item in args.env:
        if "=" in item:
            k, v = item.split("=", 1)
            extra_env[k] = v

    serve(args.listen_port, args.bind_ip, args.python, args.module,
          extra_env, args.log_file or None,
          command=args.command or None, command_args=args.cmd_arg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
