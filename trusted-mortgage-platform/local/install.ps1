# Trusted Mortgage Platform - local install for Windows (PowerShell 5+ or 7).
#
#   powershell -ExecutionPolicy Bypass -File local\install.ps1
#   powershell -ExecutionPolicy Bypass -File local\install.ps1 -ApexUrl http://127.0.0.1:11434 -SkipTests
#
# Safe to run again: it reuses the virtual environment and never overwrites an existing .env value.
param(
    [string]$ApexUrl = "",
    [switch]$SkipTests,
    [switch]$SkipApexCheck
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
Write-Host "== Trusted Mortgage Platform: local install in $Root"

# 1. Python 3.12 or newer
$pyExe = $null; $pyArgs = @()
foreach ($cand in @(@("py", "-3.13"), @("py", "-3.12"), @("python3"), @("python"))) {
    $exe = $cand[0]; $extra = @($cand | Select-Object -Skip 1)
    try {
        $v = & $exe @extra -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $v -and ([version]$v -ge [version]"3.12")) { $pyExe = $exe; $pyArgs = $extra; break }
    } catch { }
}
if (-not $pyExe) { throw "Python 3.12 or newer is needed. Install it from python.org (tick 'Add to PATH') and run this again." }
Write-Host "   Python: $pyExe $pyArgs"

# 2. Virtual environment and packages
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    & $pyExe @pyArgs -m venv .venv
}
$vpy = Join-Path $Root ".venv\Scripts\python.exe"
& $vpy -m pip install --quiet --upgrade pip
& $vpy -m pip install --quiet -e ".[dev]"
if ($LASTEXITCODE -ne 0) { throw "package install failed" }
Write-Host "   packages installed"

# 3. .env (never committed; existing values are kept)
$envFile = Join-Path $Root ".env"
if (-not (Test-Path $envFile)) { New-Item -ItemType File -Path $envFile | Out-Null }
$existing = @{}
Get-Content $envFile | ForEach-Object { if ($_ -match "^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=") { $existing[$Matches[1]] = $true } }
function Add-EnvLine($key, $value) {
    if (-not $existing.ContainsKey($key)) { Add-Content -Path $envFile -Value "$key=$value"; $existing[$key] = $true; Write-Host "   .env: set $key" }
}
Add-EnvLine "TMAP_SECRET_KEY" (& $vpy -c "from tmap.kernel.crypto import new_key; print(new_key())")
Add-EnvLine "DATABASE_URL" ("sqlite:///" + ((Join-Path $Root "tmap-local.db") -replace "\\", "/"))
Add-EnvLine "TMAP_INSECURE_COOKIES" "1"
if (-not $ApexUrl) {
    foreach ($u in @("http://127.0.0.1:11434", "http://localhost:11434")) {
        try { Invoke-RestMethod -Uri "$u/api/version" -TimeoutSec 5 | Out-Null; $ApexUrl = $u; break } catch { }
    }
}
if ($ApexUrl) { Add-EnvLine "APEX_URL" $ApexUrl } else { Write-Host "   APEX not found on port 11434; set APEX_URL in .env when you know its address." }

# 4. Tests
if (-not $SkipTests) {
    & $vpy -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "tests failed; nothing else was changed" }
}

# 5. APEX check (writes local-reports\apex-check.json for the cloud build to read)
if (-not $SkipApexCheck) {
    & $vpy scripts\apex_check.py --write
    Write-Host "   APEX check exit code: $LASTEXITCODE (0 = every route works, 1 = some models missing, 2 = not reachable)"
}

Write-Host ""
Write-Host "== Done. Next:"
Write-Host "   First owner account:  .venv\Scripts\python.exe scripts\create_owner.py --email you@example.com --name `"Your Name`""
Write-Host "   Start everything:     powershell -ExecutionPolicy Bypass -File local\start.ps1"
Write-Host "   Then open:            http://127.0.0.1:8000/admin"
