$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$svcName='AVEVA Enterprise License Product Service'
$svcDir='C:/Program Files\Common Files\ArchestrA\Licensing Framework\License API2\Service'
$pool='C:/ProgramData/AVEVA/Licensing/LocalLicensePool'
$toolDir='C:/flx_deploy'

W ('=== stop -> swap -> start ' + (Get-Date -Format 'HH:mm:ss') + ' ===')
$b = Get-Process -Name 'ProductLicenseServicegRPC' -ErrorAction SilentlyContinue
if($b){ W ('  old pid=' + $b.Id + ' start=' + $b.StartTime) }

try {
  Stop-Service -Name $svcName -Force
  (Get-Service -Name $svcName).WaitForStatus('Stopped','00:01:30')
  W '  stopped'
} catch { W ('  stop FAIL ' + $_.Exception.Message) }
Start-Sleep -Seconds 2

$ok = $false
for($i=1; $i -le 10; $i++){
  try {
    Copy-Item 'Z:/D/flx_deploy/FlxCore64.dll' (Join-Path $svcDir 'FlxCore64.dll') -Force -ErrorAction Stop
    $ok = $true; break
  } catch {
    Start-Sleep -Seconds 2
  }
}
if($ok){
  W ('  dll copied sha=' + (Get-FileHash (Join-Path $svcDir 'FlxCore64.dll') -Algorithm SHA256).Hash.Substring(0,16))
} else { W '  dll copy FAILED after retries' }

try {
  Start-Service -Name $svcName
  (Get-Service -Name $svcName).WaitForStatus('Running','00:01:30')
  W '  started'
} catch { W ('  start FAIL ' + $_.Exception.Message) }
Start-Sleep -Seconds 5

$a = Get-Process -Name 'ProductLicenseServicegRPC' -ErrorAction SilentlyContinue
if($a){
  W ('  new pid=' + $a.Id + ' start=' + $a.StartTime)
  try {
    $a.Modules | Where-Object { $_.ModuleName -like '*FlxCore64*' } | ForEach-Object {
      W ('  loaded sha=' + (Get-FileHash $_.FileName -Algorithm SHA256).Hash.Substring(0,16))
    }
  } catch { W ('  modules read FAIL ' + $_.Exception.Message) }
} else { W '  process NOT running' }

W '--- e2e ---'
$trace = Join-Path $toolDir 'e2e_trace.log'
if(Test-Path $trace){ Remove-Item $trace -Force }
$env:FLXCORE64_TRACE = $trace
$env:FLXCORE64_LICENSE = (Join-Path $pool 'FlxCore64.loc')
Push-Location $toolDir
$out = & dotnet test.dll (Join-Path $pool 'FlxCore64.loc') "$env:TEMP\flxnow" 2>&1
Pop-Location
$out | Select-String -Pattern 'RESULT|ACQUIRED|TOTAL FEATURES|EXCEPTION|inner|FAIL' | ForEach-Object { W ('  ' + $_.Line) }
W '--- trace tail ---'
if(Test-Path $trace){ Get-Content $trace | Select-Object -Last 10 | ForEach-Object { W ('  ' + $_) } }

W '=== DONE ==='
$script:body | Out-File 'Z:/D/flx_deploy/restart_e2e.txt' -Encoding UTF8 -Force
