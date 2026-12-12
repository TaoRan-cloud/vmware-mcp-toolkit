$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$svcName='AVEVA Enterprise License Product Service'
$pool='C:/ProgramData/AVEVA/Licensing/LocalLicensePool'
$toolDir='C:/flx_deploy'
$dst = Join-Path $pool 'FlxCore64.loc'

W ('=== fix cert ' + (Get-Date -Format 'HH:mm:ss') + ' ===')
$cur = Get-Item $dst
W ('  before: size=' + $cur.Length + ' mtime=' + $cur.LastWriteTime.ToString('MM-dd HH:mm:ss'))

try { Stop-Service -Name $svcName -Force; (Get-Service -Name $svcName).WaitForStatus('Stopped','00:01:30'); W '  stopped' } catch { W ('  stop FAIL ' + $_.Exception.Message) }

Copy-Item $dst ($dst + '.bak_wronghost_' + (Get-Date -Format 'HHmmss')) -Force
Copy-Item 'Z:/D/flx_deploy/FlxCore64_perm.loc' $dst -Force
$a = Get-Item $dst
W ('  after : size=' + $a.Length + ' sha=' + (Get-FileHash $dst -Algorithm SHA256).Hash.Substring(0,16))

W '--- verify pool cert ---'
(& (Join-Path $toolDir 'LicenseTool.exe') verify-loc $dst 2>&1) | Select-String -Pattern 'fingerprint:|features:|SIGNATURE|STATE' | ForEach-Object { W ('  ' + $_.Line.Trim()) }

try { Start-Service -Name $svcName; (Get-Service -Name $svcName).WaitForStatus('Running','00:01:30'); W '  started' } catch { W ('  start FAIL ' + $_.Exception.Message) }
Start-Sleep -Seconds 5

W '--- e2e ---'
$trace = Join-Path $toolDir 'e2e_trace.log'
if(Test-Path $trace){ Remove-Item $trace -Force }
$env:FLXCORE64_TRACE = $trace
$env:FLXCORE64_LICENSE = $dst
Push-Location $toolDir
$out = & dotnet test.dll $dst "$env:TEMP\flxfix" 2>&1
Pop-Location
$out | Select-String -Pattern 'RESULT|ACQUIRED|TOTAL FEATURES|EXCEPTION|inner|FAIL' | ForEach-Object { W ('  ' + $_.Line) }
W '--- trace tail ---'
if(Test-Path $trace){ Get-Content $trace | Select-Object -Last 6 | ForEach-Object { W ('  ' + $_) } }
W '=== DONE ==='
$script:body | Out-File 'Z:/D/flx_deploy/fix_cert.txt' -Encoding UTF8 -Force
