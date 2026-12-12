$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$svc='AVEVA Enterprise License Product Service'
$pool='C:/ProgramData/AVEVA/Licensing/LocalLicensePool'
W ('=== final check ' + (Get-Date -Format 'HH:mm:ss') + ' ===')
$s = Get-Service -Name $svc -ErrorAction SilentlyContinue
W ('  svc: ' + $s.Status)
$c = Join-Path $pool 'FlxCore64.loc'
W ('  cert: ' + (Get-Item $c).Length + '  ' + (Get-FileHash $c -Algorithm SHA256).Hash.Substring(0,16))
(& 'C:/flx_deploy/LicenseTool.exe' verify-loc $c 2>&1) | Select-String -Pattern 'fingerprint:|features:|SIGNATURE|STATE' | ForEach-Object { W ('  ' + $_.Line.Trim()) }
$env:FLXCORE64_LICENSE = $c
Push-Location 'C:/flx_deploy'
$out = & dotnet test.dll $c "$env:TEMP\flxfinal" 2>&1
Pop-Location
$out | Select-String -Pattern 'RESULT|ACQUIRED|TOTAL FEATURES' | ForEach-Object { W ('  ' + $_.Line) }
W '=== DONE ==='
$script:body | Out-File 'Z:/D/flx_deploy/final_state.txt' -Encoding UTF8 -Force
