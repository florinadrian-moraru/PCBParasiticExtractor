# Makes the application's private Python environment: <AppDir>\.venv with the packages of requirements.txt.
# Called by the installer; can be run again by hand to repair an installation:
#   powershell -ExecutionPolicy Bypass -File setup_env.ps1 -AppDir "<install folder>" -Python "<python.exe>"
param(
    [Parameter(Mandatory = $true)][string]$AppDir,
    [string]$Python = "py"
)
$ErrorActionPreference = "Continue"
$log = Join-Path $AppDir "installer\setup_env.log"
Start-Transcript -Path $log -Force | Out-Null
Write-Host "PCB Parasitic Extractor: setting up the Python packages in $AppDir\.venv"
Write-Host "(this window closes by itself)`n"

$venv = Join-Path $AppDir ".venv"
$vpy = Join-Path $venv "Scripts\python.exe"
if (Test-Path $vpy) {
    & $vpy -c "import sys" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "The environment is broken (its Python was removed or changed): making it again."
        Remove-Item -Recurse -Force $venv
    }
}
if (-not (Test-Path $vpy)) {
    & $Python -m venv $venv
    if ($LASTEXITCODE -ne 0) { Write-Host "ERROR: could not make the environment with $Python"; Stop-Transcript; exit 1 }
}
& $vpy -m pip install --disable-pip-version-check --upgrade pip
& $vpy -m pip install --disable-pip-version-check -r (Join-Path $AppDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { Write-Host "ERROR: pip could not install the packages"; Stop-Transcript; exit 2 }
& $vpy -c "import PySide6, pypeec, gerbonara, pyvista, scipy, matplotlib; print('packages OK')"
if ($LASTEXITCODE -ne 0) { Write-Host "ERROR: a package does not import"; Stop-Transcript; exit 3 }
Stop-Transcript | Out-Null
exit 0
