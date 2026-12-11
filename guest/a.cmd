@echo off
rem a.cmd — 后台启动常驻代理（客户机侧）
rem 主机通过 VNC 在运行框里输入 "Z:\D\v\a.cmd" 即可。只需做一次。
setlocal
set "R=%~dp0"
start "" /min "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%R%agent.ps1"
endlocal
