$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

$model   = "qwen3.5-9b:latest"
$think   = $false
$maxTok  = 2048
$temp    = 0.7
$history = New-Object System.Collections.ArrayList
$apiBase = "http://127.0.0.1:11434"

function Test-Server {
  try {
    $null = Invoke-RestMethod -Uri "$apiBase/api/tags" -TimeoutSec 5
    return $true
  } catch {
    return $false
  }
}

function Show-Banner {
  Write-Host ""
  Write-Host "  Ollama 本地模型" -ForegroundColor Cyan
  $tl = "关"
  if ($think) { $tl = "开" }
  $line1 = "  模型 " + $model + "   思考 " + $tl + "   温度 " + $temp
  Write-Host $line1 -ForegroundColor DarkGray
  Write-Host "  /think 开思考    /nothink 关思考    /model 名称 换模型" -ForegroundColor DarkGray
  Write-Host "  /temp 数值 调温度    /clear 清空对话    /exit 退出" -ForegroundColor DarkGray
  try {
    $ps = Invoke-RestMethod -Uri "$apiBase/api/ps" -TimeoutSec 5
    if ($ps.models.Count -gt 0) {
      $m  = $ps.models[0]
      $gb = [math]::Round($m.size / 1GB, 2)
      $dev = "CPU"
      if ($m.size_vram -gt 0) { $dev = "GPU" }
      Write-Host ("  已加载 " + $m.name + "  " + $gb + " GB  " + $dev) -ForegroundColor DarkGray
    } else {
      Write-Host "  当前无模型驻留显存（首次提问会加载，约 10 到 40 秒）" -ForegroundColor DarkGray
    }
  } catch { }
  Write-Host ""
}

function Ask-Model($text) {
  $null = $history.Add(@{ role = "user"; content = $text })
  $body = @{
    model    = $model
    messages = @($history)
    stream   = $false
    think    = $think
    options  = @{ num_predict = $maxTok; temperature = $temp }
  }
  $json  = ($body | ConvertTo-Json -Depth 10 -Compress)
  $bytes = [Text.Encoding]::UTF8.GetBytes($json)
  $sw = [Diagnostics.Stopwatch]::StartNew()
  try {
    $r = Invoke-RestMethod -Uri "$apiBase/api/chat" -Method Post -Body $bytes -ContentType "application/json" -TimeoutSec 3600
  } catch {
    $emsg = $_.Exception.Message
    Write-Host ("  请求失败: " + $emsg) -ForegroundColor Red
    $history.RemoveAt($history.Count - 1)
    return
  }
  $sw.Stop()
  if ($think) {
    if ($r.message.thinking) {
      Write-Host "  [思考过程]" -ForegroundColor DarkGray
      $th = ($r.message.thinking -replace "`n", "`n  ")
      Write-Host ("  " + $th) -ForegroundColor DarkGray
    }
  }
  Write-Host ""
  $ans = ($r.message.content -replace "`n", "`n  ")
  Write-Host ("  " + $ans)
  Write-Host ""
  $tps = 0.0
  if ($r.eval_duration -gt 0) { $tps = $r.eval_count / ($r.eval_duration / 1e9) }
  $tps  = [math]::Round($tps, 1)
  $secs = [math]::Round($sw.Elapsed.TotalSeconds, 1)
  $stat = "  [" + $r.eval_count + " tok  " + $tps + " tok/s  " + $secs + "s]"
  Write-Host $stat -ForegroundColor DarkGray
  $null = $history.Add(@{ role = "assistant"; content = $r.message.content })
  while ($history.Count -gt 30) { $history.RemoveAt(0) }
}

if (-not (Test-Server)) {
  Write-Host ""
  Write-Host "  Ollama 服务未运行，正在后台启动 ..." -ForegroundColor Yellow
  $env:OLLAMA_MODELS            = "$PSScriptRoot\models"
  $env:OLLAMA_HOST              = "127.0.0.1:11434"
  $env:OLLAMA_KEEP_ALIVE        = "30s"
  $env:OLLAMA_FLASH_ATTENTION   = "1"
  $env:OLLAMA_NUM_PARALLEL      = "1"
  $env:OLLAMA_MAX_LOADED_MODELS = "1"
  Start-Process -FilePath "$PSScriptRoot\ollama\ollama.exe" -ArgumentList "serve" -WindowStyle Hidden -RedirectStandardOutput "$PSScriptRoot\serve.log" -RedirectStandardError "$PSScriptRoot\serve.err.log"
  $up = $false
  for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 500
    if (Test-Server) { $up = $true; break }
  }
  if (-not $up) {
    Write-Host "  启动失败，查看 $PSScriptRoot\serve.err.log" -ForegroundColor Red
    $null = Read-Host "  按回车退出"
    return
  }
  Write-Host "  服务已就绪" -ForegroundColor Green
}

Show-Banner
$running = $true
while ($running) {
  $line = Read-Host "你"
  if ($null -eq $line) { $running = $false; break }
  if ([string]::IsNullOrWhiteSpace($line)) { continue }
  $cmd = $line.Trim()
  if ($cmd -eq "/exit") { $running = $false; break }
  if ($cmd -eq "/quit") { $running = $false; break }
  if ($cmd -eq "/think") { $think = $true; Write-Host "  思考已开" -ForegroundColor DarkGray; continue }
  if ($cmd -eq "/nothink") { $think = $false; Write-Host "  思考已关" -ForegroundColor DarkGray; continue }
  if ($cmd -eq "/clear") { $history.Clear(); Write-Host "  对话已清空" -ForegroundColor DarkGray; continue }
  if ($cmd -match "^/model\s+(.+)$") { $model = $Matches[1].Trim(); Write-Host ("  模型切到 " + $model) -ForegroundColor DarkGray; continue }
  if ($cmd -match "^/temp\s+([\d.]+)$") { $temp = [double]$Matches[1]; Write-Host ("  温度设为 " + $temp) -ForegroundColor DarkGray; continue }
  if ($cmd.StartsWith("/")) { Write-Host "  未知命令" -ForegroundColor Yellow; continue }
  Ask-Model $line
}
Write-Host ""
Write-Host "  再见" -ForegroundColor DarkGray
