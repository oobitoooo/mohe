<#
.SYNOPSIS  调用本机 Ollama 模型
.EXAMPLE   .\ask.ps1 "用三句话解释什么是显存带宽"
.EXAMPLE   .\ask.ps1 "9.11 和 9.9 哪个大" -Think
.EXAMPLE   Get-Content .\a.md -Raw | .\ask.ps1 "总结这份文档"
#>
param(
  [Parameter(Position = 0)][string]$Prompt,
  [string]$Model = "qwen3.5-9b:latest",
  [switch]$Think,
  [int]$MaxTokens = 1024,
  [double]$Temperature = 0.7
)
$ErrorActionPreference = "Stop"

$text = $Prompt
if ([string]::IsNullOrWhiteSpace($text)) {
  $piped = @($input)
  if ($piped.Count -gt 0) { $text = ($piped | Out-String).Trim() }
}
if ([string]::IsNullOrWhiteSpace($text)) {
  Write-Host '用法: .\ask.ps1 "你的问题" [-Model 模型名] [-Think] [-MaxTokens N]'
  return
}

$body = @{
  model    = $Model
  messages = @(@{ role = "user"; content = $text })
  stream   = $false
  think    = [bool]$Think
  options  = @{ num_predict = $MaxTokens; temperature = $Temperature }
}
$json  = ($body | ConvertTo-Json -Depth 8 -Compress)
$bytes = [Text.Encoding]::UTF8.GetBytes($json)
$sw = [Diagnostics.Stopwatch]::StartNew()
try {
  $r = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/chat" -Method Post -Body $bytes -ContentType "application/json" -TimeoutSec 1800
} catch {
  Write-Host "调用失败: $($_.Exception.Message)" -ForegroundColor Red
  Write-Host "服务没起来？运行 $PSScriptRoot\start-ollama.cmd"
  return
}
$sw.Stop()

if ($Think -and $r.message.thinking) {
  Write-Host "--- 思考 ---" -ForegroundColor DarkGray
  Write-Host $r.message.thinking -ForegroundColor DarkGray
  Write-Host "--- 回答 ---" -ForegroundColor DarkGray
}
Write-Host $r.message.content

$tps = 0
if ($r.eval_duration -gt 0) { $tps = $r.eval_count / ($r.eval_duration / 1e9) }
Write-Host ("[{0} | {1} tok | {2:N1} tok/s | {3:N1}s]" -f $Model, $r.eval_count, $tps, $sw.Elapsed.TotalSeconds) -ForegroundColor DarkGray
