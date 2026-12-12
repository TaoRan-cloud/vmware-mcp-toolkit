$ErrorActionPreference = 'Continue'
$body = ''
function W($t) { $script:body += ($t + "`n") }

$src     = 'Z:/D/flx_deploy'
$svcName = 'AVEVA Enterprise License Product Service'
$svcDir  = 'C:/Program Files\Common Files\ArchestrA\Licensing Framework\License API2\Service'
$pool    = 'C:/ProgramData/AVEVA/Licensing/LocalLicensePool'
$toolDir = 'C:/flx_deploy'

W ('=== v2 deploy (RSA) ' + (Get-Date) + ' ===')
W ('src dll=' + (Test-Path "$src\FlxCore64.dll") + '  src loc=' + (Test-Path "$src\FlxCore64_perm.loc"))

try {
  Stop-Service -Name $svcName -Force
  (Get-Service -Name $svcName).WaitForStatus('Stopped','00:01:00')
  W 'svc stopped'
} catch { W ('stop FAIL ' + $_.Exception.Message) }

$dll = Join-Path $svcDir 'FlxCore64.dll'
try {
  if (Test-Path $dll) { Copy-Item $dll 'C:/flx_dll_prev_hmac.dll' -Force }
  Copy-Item "$src\FlxCore64.dll" $dll -Force
  W ('dll size=' + (Get-Item $dll).Length + ' sha256=' + (Get-FileHash $dll -Algorithm SHA256).Hash)
} catch { W ('dll FAIL ' + $_.Exception.Message) }

try {
  if (!(Test-Path $toolDir)) { New-Item -ItemType Directory -Path $toolDir -Force | Out-Null }
  Get-ChildItem $pool -Filter '*.loc' -File | ForEach-Object {
    Copy-Item $_.FullName ($_.FullName + '.bak_oldkey') -Force
    Remove-Item $_.FullName -Force
    W ('retired ' + $_.Name)
  }
  Copy-Item "$src\FlxCore64_perm.loc" (Join-Path $pool 'FlxCore64.loc') -Force
  W ('cert size=' + (Get-Item (Join-Path $pool 'FlxCore64.loc')).Length)
} catch { W ('cert FAIL ' + $_.Exception.Message) }

try { Copy-Item "$src\LicenseTool_v2.exe" (Join-Path $toolDir 'LicenseTool.exe') -Force; W 'tool updated' } catch { W ('tool FAIL ' + $_.Exception.Message) }

try {
  Start-Service -Name $svcName
  (Get-Service -Name $svcName).WaitForStatus('Running','00:01:00')
  W ('svc=' + (Get-Service -Name $svcName).Status)
} catch { W ('start FAIL ' + $_.Exception.Message) }

W '--- verify pool cert ---'
try {
  (& (Join-Path $toolDir 'LicenseTool.exe') verify-loc (Join-Path $pool 'FlxCore64.loc') 2>&1) |
    Select-String -Pattern 'fingerprint:|valid until|features:|SIGNATURE|STATE' | ForEach-Object { W ('  ' + $_.Line) }
} catch { W ('verify FAIL ' + $_.Exception.Message) }

W '--- e2e ---'
try {
  $trace = Join-Path $toolDir 'v2_trace.log'
  if (Test-Path $trace) { Remove-Item $trace -Force }
  $env:FLXCORE64_TRACE = $trace
  $env:FLXCORE64_LICENSE = (Join-Path $pool 'FlxCore64.loc')
  Push-Location $toolDir
  $out = & dotnet test.dll (Join-Path $pool 'FlxCore64.loc') "$env:TEMP\flxv2" 2>&1
  Pop-Location
  $out | Select-String -Pattern 'RESULT|ACQUIRED|TOTAL FEATURES|EXCEPTION|\[1\]|\[2\]|\[3\]|\[5\]' | ForEach-Object { W ('  ' + $_.Line) }
  if (Test-Path $trace) { (Get-Content $trace | Select-String 'OPEN enter') | ForEach-Object { W ('  ' + $_.Line) } }
} catch { W ('e2e FAIL ' + $_.Exception.Message) }

W '=== DONE ==='
$outFile = 'Z:/D/flx_deploy/v2_result.txt'
try { $script:body | Out-File -FilePath $outFile -Encoding UTF8 -Force } catch {}
