$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
W '=== 查找所有 FlxCore64.dll ==='
$paths = @(
  'C:/flx_deploy',
  'C:/Program Files\Common Files\ArchestrA\Licensing Framework\License API2\Service',
  'C:/Program Files\Common Files\ArchestrA\Licensing Framework\License API2',
  'C:/Program Files (x86)\Common Files\ArchestrA\Licensing Framework\License API2'
)
foreach($p in $paths){
  if(Test-Path $p){
    Get-ChildItem $p -Filter 'FlxCore64.dll' -File -Recurse -ErrorAction SilentlyContinue | ForEach-Object {
      W ('  ' + $_.FullName + '  ' + $_.Length + '  ' + (Get-FileHash $_.FullName -Algorithm SHA256).Hash.Substring(0,16))
    }
  }
}
W '=== 池目录 ==='
Get-ChildItem 'C:/ProgramData/AVEVA/Licensing/LocalLicensePool' -File -ErrorAction SilentlyContinue | ForEach-Object { W ('  ' + $_.Name + '  ' + $_.Length) }
W '=== ProgramData\FlxCore64 ==='
Get-ChildItem 'C:/ProgramData/FlxCore64' -File -ErrorAction SilentlyContinue | ForEach-Object { W ('  ' + $_.Name + '  ' + $_.Length) }
W '=== C:/flx_deploy 内容 ==='
Get-ChildItem 'C:/flx_deploy' -File -ErrorAction SilentlyContinue | ForEach-Object { W ('  ' + $_.Name + '  ' + $_.Length) }
$script:body | Out-File 'Z:/D/flx_deploy/diag_v2.txt' -Encoding UTF8 -Force
