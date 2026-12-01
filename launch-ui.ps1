# 启动本地大模型 Web UI（webgate：静态页面 + 联网检索接口）
$ErrorActionPreference = "Stop"
$port   = 8765
$uiDir  = "$PSScriptRoot\ui"
$gateway = "$PSScriptRoot\webgate.py"
$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = (Get-Command python3 -ErrorAction SilentlyContinue).Source }
if (-not $python) {
  Write-Host "找不到 python。装一个 Python 3.9+ 并勾选 Add to PATH，再重试。" -ForegroundColor Red
  exit 1
}
$url    = "http://127.0.0.1:$port/"
$edge   = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

function Test-Port($p) {
  try { $c = New-Object Net.Sockets.TcpClient; $c.Connect("127.0.0.1", $p); $c.Close(); return $true }
  catch { return $false }
}
function Test-Gateway($p) {
  try {
    $j = Invoke-RestMethod -Uri "http://127.0.0.1:$p/api/health" -TimeoutSec 3
    return [bool]$j.ok
  } catch { return $false }
}
function Test-Ollama {
  try { $null = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 4; return $true }
  catch { return $false }
}

if (-not (Test-Ollama)) {
  Write-Host "启动 Ollama 服务 ..."
  $env:OLLAMA_MODELS            = "$PSScriptRoot\models"
  $env:OLLAMA_HOST              = "127.0.0.1:11434"
  $env:OLLAMA_KEEP_ALIVE        = "30s"
  $env:OLLAMA_FLASH_ATTENTION   = "1"
  $env:OLLAMA_NUM_PARALLEL      = "1"
  $env:OLLAMA_MAX_LOADED_MODELS = "3"
  Start-Process -FilePath "$PSScriptRoot\ollama\ollama.exe" -ArgumentList "serve" -WindowStyle Hidden `
    -RedirectStandardOutput "$PSScriptRoot\serve.log" -RedirectStandardError "$PSScriptRoot\serve.err.log"
  $ok = $false
  for ($i = 0; $i -lt 40; $i++) { Start-Sleep -Milliseconds 500; if (Test-Ollama) { $ok = $true; break } }
  if (-not $ok) { Write-Host "Ollama 启动失败，看 $PSScriptRoot\serve.err.log" -ForegroundColor Red; exit 1 }
  Write-Host "Ollama 就绪"
}

if (-not (Test-Gateway $port)) {
  if (Test-Port $port) {
    Write-Host "8765 上跑的是旧的静态服务，先跑 stop-ui.cmd 或关掉那个 python 进程" -ForegroundColor Yellow
    exit 1
  }
  Write-Host "启动网关 $port ..."
  if (-not (Test-Path $python))  { Write-Host "找不到 python" -ForegroundColor Red; exit 1 }
  if (-not (Test-Path $gateway)) { Write-Host "找不到 webgate.py" -ForegroundColor Red; exit 1 }
  Start-Process -FilePath $python -ArgumentList "`"$gateway`"","$port" `
    -WindowStyle Hidden `
    -RedirectStandardOutput "$PSScriptRoot\webgate.out.log" `
    -RedirectStandardError "$PSScriptRoot\webgate.err.log"
  $ok = $false
  for ($i = 0; $i -lt 30; $i++) { Start-Sleep -Milliseconds 400; if (Test-Gateway $port) { $ok = $true; break } }
  if (-not $ok) { Write-Host "网关启动失败，看 $PSScriptRoot\webgate.err.log" -ForegroundColor Red; exit 1 }
  Write-Host "网关就绪（含 /api/research 联网接口）"
}

$stamp = (Get-Date).Ticks
if (Test-Path $edge) {
  Start-Process -FilePath $edge -ArgumentList "--app=$url`?v=$stamp","--window-size=1360,880"
} else {
  Start-Process $url
}
Write-Host "已打开界面"
Start-Sleep -Seconds 1
