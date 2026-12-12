# Starts the web app and the background worker. Ctrl+C stops the web app; the worker window closes with it.
param([int]$Port = 8000)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$vpy = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $vpy)) { throw "Run local\install.ps1 first." }
$worker = Start-Process -FilePath $vpy -ArgumentList "-m", "tmap.worker" -WorkingDirectory $Root -PassThru -WindowStyle Minimized
Write-Host "worker started (pid $($worker.Id)); web on http://127.0.0.1:$Port/admin"
try {
    & $vpy -m uvicorn tmap.app:create_app --factory --host 127.0.0.1 --port $Port
} finally {
    if (-not $worker.HasExited) { Stop-Process -Id $worker.Id -Force }
}
