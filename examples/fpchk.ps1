$ErrorActionPreference='Continue'
$body=''
function W($t){ $script:body += ($t + "`n") }
$tool='C:/flx_deploy/LicenseTool.exe'

W '=== LicenseTool fp ==='
(& $tool fp 2>&1) | ForEach-Object { W ('  ' + $_) }

$mg = (Get-ItemProperty 'HKLM:/SOFTWARE/Microsoft/Cryptography' -Name MachineGuid -ErrorAction SilentlyContinue).MachineGuid
W ('  MachineGuid = ' + $mg)
$vol = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='C:'" -ErrorAction SilentlyContinue
$serial = ''
if($vol){ $serial = [string]$vol.VolumeSerialNumber }
W ('  C: serial   = ' + $serial)
W ('  computer    = ' + $env:COMPUTERNAME)

$material = "$mg$serial$env:COMPUTERNAME"
$h = [Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($material))
$hex = ($h | ForEach-Object { $_.ToString('x2') }) -join ''
W ('  material    = ' + $material)
W ('  computed fp = ' + $hex.Substring(0,32))
W ('  cert hostid = d9c633ae8a5839e9d1135b53bd93e9dc')
if($hex.Substring(0,32) -eq 'd9c633ae8a5839e9d1135b53bd93e9dc'){ W '  => MATCH' } else { W '  => MISMATCH' }

W '=== pool inventory ==='
Get-ChildItem 'C:/ProgramData/AVEVA/Licensing/LocalLicensePool' -File | ForEach-Object { W ('  ' + $_.Name + '  ' + $_.Length + '  ' + $_.LastWriteTime.ToString('MM-dd HH:mm:ss')) }
W '=== DONE ==='
$script:body | Out-File 'Z:/D/flx_deploy/fp_chk.txt' -Encoding UTF8 -Force
