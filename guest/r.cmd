@echo off
rem r.cmd — 短启动器（客户机侧）
rem 主机通过 VNC 在运行框里输入 "Z:\D\v\r.cmd" 触发一次任务扫描。
rem 路径刻意做得很短、且不含下划线：VNC 输入时下划线容易被输成减号。
setlocal
set "R=%~dp0"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%R%r.ps1"
endlocal
