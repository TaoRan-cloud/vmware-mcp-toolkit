$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$src='Z:/D/flx_deploy'
$toolDir='C:/flx_deploy'
$pool='C:/ProgramData/AVEVA/Licensing/LocalLicensePool'

W ('=== fix local dll + e2e ' + (Get-Date) + ' ===')
Copy-Item "$src\FlxCore64.dll" (Join-Path $toolDir 'FlxCore64.dll') -Force
W ('local dll sha256=' + (Get-FileHash (Join-Path $toolDir 'FlxCore64.dll') -Algorithm SHA256).Hash.Substring(0,16))
if (Test-Path (Join-Path $toolDir 'FlxCore64_vm.loc')) {
  Move-Item (Join-Path $toolDir 'FlxCore64_vm.loc') (Join-Path $toolDir 'FlxCore64_vm.loc.bak_oldkey') -Force
  W 'retired local stale cert'
}

$trace = Join-Path $toolDir 'v2_trace.log'
if (Test-Path $trace) { Remove-Item $trace -Force }
$env:FLXCORE64_TRACE = $trace
$env:FLXCORE64_LICENSE = (Join-Path $pool 'FlxCore64.loc')

Push-Location $toolDir
$out = & dotnet test.dll (Join-Path $pool 'FlxCore64.loc') "$env:TEMP\flxv3" 2>&1
Pop-Location
$out | Select-String -Pattern 'RESULT|ACQUIRED|TOTAL FEATURES|EXCEPTION|inner' | ForEach-Object { W ('  ' + $_.Line) }
W '--- trace ---'
if (Test-Path $trace) { (Get-Content $trace | Select-String 'OPEN enter') | Select-Object -Last 3 | ForEach-Object { W ('  ' + $_.Line) } }
W '=== DONE ==='
$script:body | Out-File 'Z:/D/flx_deploy/v2_fix.txt' -Encoding UTF8 -Force
