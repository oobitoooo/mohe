param(
  [Parameter(Mandatory=$true)][string]$Model,
  [int]$MaxTokens = 300
)

$ErrorActionPreference = "Stop"

function Get-GpuMem {
  $o = & "C:\Windows\System32\nvidia-smi.exe" --query-gpu=memory.used,memory.total --format=csv,noheader,nounits
  $p = $o -split ","
  return [pscustomobject]@{ usedMB = [int]$p[0].Trim(); totalMB = [int]$p[1].Trim() }
}

Write-Host ("==== {0} ====" -f $Model) -ForegroundColor Cyan

$before = Get-GpuMem
Write-Host ("GPU baseline: {0} MiB / {1} MiB" -f $before.usedMB, $before.totalMB)

$prompt = "用中文详细解释一下：为什么在本地跑大模型时，显存一旦装不下权重就会慢十倍以上？请从内存带宽差异的角度说明。"

$body = @{
  model   = $Model
  prompt  = $prompt
  stream  = $false
  options = @{ num_predict = $MaxTokens; temperature = 0.7 }
} | ConvertTo-Json -Depth 6

Write-Host "generating ..." -ForegroundColor Yellow
$sw = [Diagnostics.Stopwatch]::StartNew()
$r = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/generate" -Method Post `
       -Body ([Text.Encoding]::UTF8.GetBytes($body)) -ContentType "application/json" -TimeoutSec 900
$sw.Stop()

$load  = $r.load_duration / 1e9
$ppCnt = [int]$r.prompt_eval_count
$ppDur = $r.prompt_eval_duration / 1e9
$genCnt = [int]$r.eval_count
$genDur = $r.eval_duration / 1e9

Write-Host ""
Write-Host "---- timing ----" -ForegroundColor Green
Write-Host ("load          : {0,8:N2} s" -f $load)
Write-Host ("prompt        : {0,8} tok in {1,7:N2} s  => {2,7:N1} tok/s" -f $ppCnt, $ppDur, ($(if($ppDur -gt 0){$ppCnt/$ppDur}else{0})))
Write-Host ("generation    : {0,8} tok in {1,7:N2} s  => {2,7:N2} tok/s" -f $genCnt, $genDur, ($(if($genDur -gt 0){$genCnt/$genDur}else{0})))
Write-Host ("wall clock    : {0,8:N2} s" -f $sw.Elapsed.TotalSeconds)

Start-Sleep -Milliseconds 800
$after = Get-GpuMem
Write-Host ""
Write-Host "---- memory ----" -ForegroundColor Green
Write-Host ("GPU used      : {0} MiB  (was {1} MiB, delta {2} MiB)" -f $after.usedMB, $before.usedMB, ($after.usedMB - $before.usedMB))

Write-Host ""
Write-Host "---- ollama ps (GPU/CPU split) ----" -ForegroundColor Green
& "$PSScriptRoot\ollama\ollama.exe" ps

Write-Host ""
Write-Host "---- answer head ----" -ForegroundColor Green
$ans = $r.response
if ($ans.Length -gt 600) { $ans = $ans.Substring(0,600) + " ..." }
Write-Host $ans
