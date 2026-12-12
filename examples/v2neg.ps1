$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$pool='C:/ProgramData/AVEVA/Licensing/LocalLicensePool'
$tool='C:/flx_deploy/LicenseTool.exe'

W '=== negative tests ==='

# 1) 篡改一个字节
$orig = Join-Path $pool 'FlxCore64.loc'
$bad  = 'C:/flx_deploy/tampered.loc'
$b = [IO.File]::ReadAllBytes($orig)
$idx = -1
for($i=0; $i -lt [Math]::Min(400,$b.Length-6); $i++){
  if($b[$i] -eq 0x0e -and $b[$i+1] -eq 0x02){ $idx = $i + 7; break }
}
if($idx -gt 0){ $b[$idx] = [byte]([int]$b[$idx] -bxor 0x01) }
[IO.File]::WriteAllBytes($bad, $b)
W ('  tampered at offset ' + $idx + ' size=' + $b.Length)
(& $tool verify-loc $bad 2>&1) | Select-String -Pattern 'SIGNATURE|STATE' | ForEach-Object { W ('    ' + $_.Line.Trim()) }

# 2) 旧 HMAC 证书（v1）应被拒
$old = Join-Path $pool 'FlxCore64.loc.bak_oldkey'
if(Test-Path $old){
  (& $tool verify-loc $old 2>&1) | Select-String -Pattern 'SIGNATURE|STATE' | ForEach-Object { W ('    old-v1: ' + $_.Line.Trim()) }
}

# 3) 截断全局签名
$tr = 'C:/flx_deploy/truncated.loc'
[IO.File]::WriteAllBytes($tr, $b[0..($b.Length-270)])
(& $tool verify-loc $tr 2>&1) | Select-String -Pattern 'PARSE|STATE' | ForEach-Object { W ('    trunc: ' + $_.Line.Trim()) }

W '=== DONE ==='
$script:body | Out-File 'Z:/D/flx_deploy/v2_neg.txt' -Encoding UTF8 -Force
