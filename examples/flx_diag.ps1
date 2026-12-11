$ErrorActionPreference = 'Continue'

Write-Output "===== FlxCore64 License Diagnostic $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ====="
Write-Output ""

Write-Output "--- [1] Host fingerprint / machine ---"
Write-Output ("Hostname : " + $env:COMPUTERNAME)

Write-Output ""
Write-Output "--- [2] License services ---"
Get-Service | Where-Object { $_.Name -match 'Licens|AVEVA|ArchestrA|Flex' -or $_.DisplayName -match 'Licens|AVEVA|ArchestrA|Flex' } | ForEach-Object {
    Write-Output ("  {0} [{1}] {2}" -f $_.Name, $_.Status, $_.DisplayName)
}

Write-Output ""
Write-Output "--- [3] License pool certificate ---"
$pool = Join-Path $env:PROGRAMDATA 'AVEVA\Licensing\LocalLicensePool'
$loc = Join-Path $pool 'FlxCore64.loc'
if (Test-Path -LiteralPath $loc) {
    $fi = Get-Item -LiteralPath $loc
    Write-Output ("  FOUND {0}  size={1} bytes  modified={2}" -f $loc, $fi.Length, $fi.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
    Write-Output ("  SHA256=" + (Get-FileHash -LiteralPath $loc -Algorithm SHA256).Hash.ToLower())
} else {
    Write-Output ("  MISSING " + $loc)
}

Write-Output ""
Write-Output "--- [4] Deployed DLLs (hash / version / size) ---"
$roots = @(
    'C:\Program Files\Common Files\ArchestrA\Licensing Framework\License API2\Service\FlxCore64.dll',
    'C:\Program Files (x86)\Common Files\ArchestrA\Licensing Framework\License API2\Service\FlxCore.dll'
)
foreach ($p in $roots) {
    if (Test-Path -LiteralPath $p) {
        $fi = Get-Item -LiteralPath $p
        $vi = $fi.VersionInfo
        $h = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLower()
        Write-Output ("  {0}" -f $p)
        Write-Output ("    size={0}  modified={1}" -f $fi.Length, $fi.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
        Write-Output ("    fileVer={0}  prodVer={1}" -f $vi.FileVersion, $vi.ProductVersion)
        Write-Output ("    SHA256={0}" -f $h)
    } else {
        Write-Output ("  NOT FOUND: " + $p)
    }
}

Write-Output ""
Write-Output "--- [5] Stray FlxCore64.loc next to DLL (should NOT exist) ---"
Get-ChildItem -Path 'C:\Program Files\Common Files\ArchestrA' -Filter 'FlxCore64.loc' -Recurse -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Output ("  STRAY: " + $_.FullName)
}

Write-Output ""
Write-Output "--- [6] Trace logs ---"
foreach ($t in @('C:\ProgramData\FlxCore64\trace64.log','C:\ProgramData\FlxCore64\trace32.log')) {
    if (Test-Path -LiteralPath $t) {
        $fi = Get-Item -LiteralPath $t
        Write-Output ("  {0}  size={1}  modified={2}" -f $t, $fi.Length, $fi.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))
    } else {
        Write-Output ("  MISSING " + $t)
    }
}

Write-Output ""
Write-Output "--- [7] Last OPEN lines from trace64.log ---"
$t64 = 'C:\ProgramData\FlxCore64\trace64.log'
if (Test-Path -LiteralPath $t64) {
    Select-String -LiteralPath $t64 -Pattern 'OPEN enter' | Select-Object -Last 3 | ForEach-Object { Write-Output ("  " + $_.Line) }
}
Write-Output "===== END ====="
