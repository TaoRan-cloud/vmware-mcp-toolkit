$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$svcName='AVEVA Enterprise License Product Service'
$svcDir='C:/Program Files\Common Files\ArchestrA\Licensing Framework\License API2\Service'
$pool='C:/ProgramData/AVEVA/Licensing/LocalLicensePool'

W ('=== snapshot ' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ===')
$s = Get-Service -Name $svcName -ErrorAction SilentlyContinue
if($s){ W ('svc: ' + $s.Status + ' / ' + $s.StartType) } else { W 'svc: NOT FOUND' }

W '--- pool ---'
Get-ChildItem $pool -File -ErrorAction SilentlyContinue | ForEach-Object {
  W ('  ' + $_.Name + '  ' + $_.Length + '  ' + $_.LastWriteTime.ToString('MM-dd HH:mm'))
}

W '--- dll in service dir ---'
foreach($f in @('FlxCore64.dll')){
  $p = Join-Path $svcDir $f
  if(Test-Path $p){
    $i = Get-Item $p
    W ('  ' + $p + '  ' + $i.Length + '  ' + (Get-FileHash $p -Algorithm SHA256).Hash.Substring(0,16) + '  ' + $i.LastWriteTime.ToString('MM-dd HH:mm'))
  } else { W ('  MISSING ' + $p) }
}

W '--- loaded module check (running process) ---'
$proc = Get-Process -Name 'ProductLicenseServicegRPC' -ErrorAction SilentlyContinue
if($proc){
  W ('  pid=' + $proc.Id + ' start=' + $proc.StartTime)
  try {
    $proc.Modules | Where-Object { $_.ModuleName -like '*Flx*' } | ForEach-Object {
      W ('  mod ' + $_.ModuleName + '  ' + $_.FileName)
    }
  } catch { W ('  modules read FAIL: ' + $_.Exception.Message) }
} else { W '  process not running' }

W '--- recent errors (Application log, 30min) ---'
$since = (Get-Date).AddMinutes(-30)
Get-WinEvent -FilterHashtable @{LogName='Application'; StartTime=$since; Level=1,2,3} -MaxEvents 25 -ErrorAction SilentlyContinue |
  ForEach-Object {
    $m = $_.Message -replace "`r`n",' '
    if($m.Length -gt 160){ $m = $m.Substring(0,160) }
    W ('  [' + $_.TimeCreated.ToString('HH:mm:ss') + '] ' + $_.ProviderName + ' #' + $_.Id + ' ' + $m)
  }
$script:body | Out-File 'Z:/D/flx_deploy/snap.txt' -Encoding UTF8 -Force
