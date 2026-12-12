$body=''
function W($t){ $script:body += ($t + "`n") }
W '=== 回滚资产 ==='
foreach($f in @('C:/flx_dll_prev_hmac.dll','C:/ProgramData/AVEVA/Licensing/LocalLicensePool/FlxCore64.loc.bak_oldkey','C:/flx_deploy/FlxCore64_vm.loc.bak_oldkey')){
  if(Test-Path $f){ $i=Get-Item $f; W ('  OK  ' + $f + '  ' + $i.Length) } else { W ('  --  ' + $f + '  (不存在)') }
}
W '=== 服务状态 ==='
$s=Get-Service 'AVEVA Enterprise License Product Service'
W ('  ' + $s.Status + ' / ' + $s.StartType)
W '=== 池内证书 ==='
Get-ChildItem 'C:/ProgramData/AVEVA/Licensing/LocalLicensePool' -File | ForEach-Object { W ('  ' + $_.Name + '  ' + $_.Length) }
$script:body | Out-File 'Z:/D/flx_deploy/v2_rollback.txt' -Encoding UTF8 -Force
