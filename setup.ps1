$ErrorActionPreference = "Stop"
$zip  = "$PSScriptRoot\dl\ollama-windows-amd64.zip"
$dest = "$PSScriptRoot\ollama"
$exe  = Join-Path $dest "ollama.exe"

Write-Host "== 1. archive check ==" -ForegroundColor Cyan
if (-not (Test-Path $zip)) { throw "archive missing: $zip" }
$len = (Get-Item $zip).Length
Write-Host ("  size: {0:N1} MB" -f ($len/1MB))
if ($len -lt 1500MB) { throw "archive looks truncated (<1500MB), re-download" }

Write-Host "== 2. extract ==" -ForegroundColor Cyan
if (Test-Path $exe) {
  Write-Host "  already extracted, skip"
} else {
  Add-Type -AssemblyName System.IO.Compression.FileSystem
  [IO.Compression.ZipFile]::ExtractToDirectory($zip, $dest)
  Write-Host "  extracted to $dest"
}
if (-not (Test-Path $exe)) { throw "ollama.exe not found after extract" }

Write-Host "== 3. version ==" -ForegroundColor Cyan
& $exe --version

Write-Host "== 4. start server ==" -ForegroundColor Cyan
$env:OLLAMA_MODELS         = "$PSScriptRoot\models"
$env:OLLAMA_HOST           = "127.0.0.1:11434"
$env:OLLAMA_KEEP_ALIVE     = "30m"
$env:OLLAMA_FLASH_ATTENTION = "1"
$env:OLLAMA_NUM_PARALLEL   = "1"
$env:OLLAMA_MAX_LOADED_MODELS = "1"
Get-Process ollama -ErrorAction SilentlyContinue | ForEach-Object {
  Write-Host "  stopping existing ollama pid=$($_.Id)"
  Stop-Process -Id $_.Id -Force
}
Start-Process -FilePath $exe -ArgumentList "serve" -WindowStyle Hidden `
  -RedirectStandardOutput "$PSScriptRoot\serve.log" -RedirectStandardError "$PSScriptRoot\serve.err.log"
Write-Host "  launched, waiting for port 11434 ..."

$ok = $false
for ($i=0; $i -lt 40; $i++) {
  Start-Sleep -Milliseconds 500
  try {
    $r = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 3
    $ok = $true; break
  } catch { }
}
if (-not $ok) {
  Write-Host "  port not ready. last stderr:" -ForegroundColor Red
  Get-Content "$PSScriptRoot\serve.err.log" -Tail 20 -ErrorAction SilentlyContinue
  throw "server did not come up"
}
Write-Host "  /api/tags OK"

Write-Host "== 5. model dir ==" -ForegroundColor Cyan
& $exe list
Write-Host "  OLLAMA_MODELS = $PSScriptRoot\models"
Write-Host "  contents:"
Get-ChildItem $PSScriptRoot\models -ErrorAction SilentlyContinue | ForEach-Object { "    $($_.Name)" }

Write-Host "== 6. gpu visible to server ==" -ForegroundColor Cyan
& "C:\Windows\System32\nvidia-smi.exe" --query-gpu=name,memory.used,memory.total --format=csv,noheader
Write-Host "  (after a model loads, ollama.exe should appear in the process list below)"
& "C:\Windows\System32\nvidia-smi.exe" --query-compute-apps=pid,process_name,used_memory --format=csv

Write-Host "== done ==" -ForegroundColor Green
