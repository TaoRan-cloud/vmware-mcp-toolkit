$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$pool='C:/ProgramData/AVEVA/Licensing/LocalLicensePool'
W '=== backups in pool ==='
Get-ChildItem $pool -File | ForEach-Object { W ('  ' + $_.Name + '  ' + $_.Length + '  ' + $_.LastWriteTime.ToString('MM-dd HH:mm:ss')) }
$bak = Get-ChildItem $pool -Filter '*.bak_wronghost_*' | Select-Object -First 1
if($bak){
  W ('  copying ' + $bak.Name)
  Copy-Item $bak.FullName 'Z:/D/flx_deploy/gui_37610.loc' -Force
}
W '=== DONE ==='
$script:body | Out-File 'Z:/D/flx_deploy/bak.txt' -Encoding UTF8 -Force
