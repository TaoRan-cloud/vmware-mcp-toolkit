# demo.ps1 — 示例任务：验证执行通道 + 打印虚拟机基本信息
# 用法：python vmctl.py run examples\demo.ps1

Write-Output "=== 通道验证 ==="
Write-Output ("计算机名 : " + $env:COMPUTERNAME)
Write-Output ("当前用户 : " + $env:USERNAME)
Write-Output ("系统     : " + (Get-CimInstance Win32_OperatingSystem).Caption)
Write-Output ("时间     : " + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'))
Write-Output ("共享盘   : " + (Test-Path 'Z:\D\v'))

Write-Output ""
Write-Output "=== 特殊字符回显测试 ==="
# 这些字符是 VNC 输入最容易出错的地方，用来验证字符映射是否正确
Write-Output 'a:b_c|d"e<f>g?h~i{j}k(l)m[n]o'
