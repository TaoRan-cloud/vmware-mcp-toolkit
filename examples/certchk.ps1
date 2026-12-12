$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$pool='C:/ProgramData/AVEVA/Licensing/LocalLicensePool'
$tool='C:/flx_deploy/LicenseTool.exe'

W '=== pool cert detail ==='
$c = Join-Path $pool 'FlxCore64.loc'
$i = Get-Item $c
W ('  size=' + $i.Length + '  mtime=' + $i.LastWriteTime.ToString('MM-dd HH:mm:ss'))
W ('  sha256=' + (Get-FileHash $c -Algorithm SHA256).Hash.Substring(0,24))

W '--- verify with new tool ---'
(& $tool verify-loc $c 2>&1) | ForEach-Object { W ('  ' + $_) }

W '--- tool identity ---'
$t = Get-Item $tool
W ('  ' + $t.FullName + '  ' + $t.Length + '  ' + $t.LastWriteTime.ToString('MM-dd HH:mm'))
W ('  sha256=' + (Get-FileHash $tool -Algorithm SHA256).Hash.Substring(0,24))

W '--- src in share ---'
foreach($f in @('FlxCore64_perm.loc','FlxCore64.loc')){
  $p = Join-Path 'Z:/D/flx_deploy' $f
  if(Test-Path $p){ W ('  ' + $f + '  ' + (Get-Item $p).Length + '  ' + (Get-FileHash $p -Algorithm SHA256).Hash.Substring(0,24)) }
}
$script:body | Out-File 'Z:/D/flx_deploy/cert_chk.txt' -Encoding UTF8 -Force
