<#
.SYNOPSIS
  本地模型通用调用器：给 agent / 脚本用，输出纯答案，不带装饰。
.DESCRIPTION
  走 127.0.0.1:11434。对话类任务用 /api/chat，OCR 用 /api/generate，向量用 /api/embed。
  默认关闭 thinking（快且干净）。支持管道喂长文本。
.PARAMETER Task
  预设任务：summarize / extract / translate / classify / rewrite / clean / en2zh / zh2en
  专用任务：ocr（逐字转写）/ table（表格转 markdown）/ figure（图表理解）/ embed（向量化）
  传 ocr|table|figure 会自动切 glm-ocr:q8_0，传 embed 自动切 embeddinggemma-2:270m。
.PARAMETER Image
  OCR 任务要识别的图片路径，可传多个。
.PARAMETER Model
  覆盖默认模型。留空按 Task 自动选。
.EXAMPLE
  .\llm.ps1 -Prompt "写一句中文问候"
.EXAMPLE
  Get-Content big.log -Raw | .\llm.ps1 -Task summarize
.EXAMPLE
  .\llm.ps1 -File a.txt -Task extract -Instruction "提取所有错误码"
.EXAMPLE
  .\llm.ps1 -Task ocr -Image $PSScriptRoot\ui\bug3.png
.EXAMPLE
  .\llm.ps1 -Task table -Image 报表.png -Model glm-ocr:q8_0
.EXAMPLE
  .\llm.ps1 -Prompt "墨匣是什么" -Task embed
#>
param(
  [Parameter(Position = 0, ValueFromPipeline = $true)][string]$Prompt,
  [string]$File,
  [ValidateSet("none", "summarize", "extract", "translate", "classify", "rewrite", "clean", "en2zh", "zh2en", "ocr", "table", "figure", "embed")]
  [string]$Task = "none",
  [string]$Instruction = "",
  [string[]]$Image = @(),
  [string]$Model = "",
  [switch]$Think,
  [int]$MaxTokens = 2048,
  [double]$Temperature = 0.2,
  [int]$TimeoutSec = 600,
  [switch]$Stats
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8

$sys = @{
  summarize = "你是文本压缩器。把输入内容压成要点，只输出要点本身，不要开场白、不要复述任务、不要结语。要点用 - 开头，每条一行。"
  extract   = "你是信息提取器。只输出被要求提取的内容本身，不要解释过程、不要加标题、不要客套。找不到就输出 NONE。"
  translate = "你是翻译器。只输出译文，不要原文、不要注释、不要说明。保持原文的段落结构和代码块。"
  en2zh     = "你是英译中翻译器。只输出中文译文，不要英文原文、不要注释。"
  zh2en     = "You are a translator. Output only the English translation, no commentary."
  classify  = "你是分类器。只输出类别名，不加任何解释。候选类别：{LABELS}"
  rewrite   = "你是改写器。只输出改写后的文本，不要说明改了什么。"
  clean     = "你是文本清洗器。去掉噪音、重复、乱码、无用标记，只输出清洗后的正文。"
  none      = "You are a precise assistant. Answer directly, no preamble, no meta commentary."
} 
$sysPrompt = $sys[$Task]
if (-not $sysPrompt) { $sysPrompt = $sys["none"] }
if ($Task -eq "classify" -and $Instruction) { $sysPrompt = $sysPrompt.Replace("{LABELS}", $Instruction) }

# ---------- 专用模型分支（OCR / 向量），先于文本输入检查 ----------
$isOcr   = @("ocr", "table", "figure") -contains $Task
$isEmbed = $Task -eq "embed"
if (-not $Model) {
  if ($isOcr)       { $Model = "glm-ocr:q8_0" }
  elseif ($isEmbed) { $Model = "embeddinggemma-2:270m" }
  else              { $Model = "qwen3.5-9b:latest" }
}

if ($isOcr) {
  if (-not $Image -or $Image.Count -eq 0) { Write-Error "OCR 任务需要 -Image <图片路径>"; exit 1 }
  $prefix = "Text Recognition:"
  if ($Task -eq "table")  { $prefix = "Table Recognition:" }
  if ($Task -eq "figure") { $prefix = "Figure Recognition:" }
  if ($Prompt)            { $prefix = $prefix + " " + $Prompt }
  $imgs = @()
  foreach ($p in $Image) {
    if (-not (Test-Path $p)) { Write-Error "图片不存在: $p"; exit 1 }
    $imgs += [Convert]::ToBase64String([IO.File]::ReadAllBytes((Resolve-Path $p).Path))
  }
  $ocrBody = @{
    model   = $Model
    prompt  = $prefix
    images  = $imgs
    stream  = $false
    think   = $false
    options = @{ temperature = 0; num_predict = $MaxTokens }
  } | ConvertTo-Json -Depth 8 -Compress
  $sw0 = [Diagnostics.Stopwatch]::StartNew()
  try {
    $r0 = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/generate" -Method Post `
            -Body ([Text.Encoding]::UTF8.GetBytes($ocrBody)) -ContentType "application/json" -TimeoutSec $TimeoutSec
  } catch {
    Write-Error ("OCR 调用失败: " + $_.Exception.Message)
    exit 1
  }
  $sw0.Stop()
  if ($Stats) {
    $tps0 = 0
    if ($r0.eval_duration -gt 0) { $tps0 = $r0.eval_count / ($r0.eval_duration / 1e9) }
    Write-Host ("[{0} 张图 / {1} out tok / {2:N1} tok/s / {3:N1}s]" -f $imgs.Count, $r0.eval_count, $tps0, $sw0.Elapsed.TotalSeconds) -ForegroundColor DarkGray
  }
  $t0 = $r0.response
  if ($t0) { $t0 = $t0.Trim() }
  Write-Output $t0
  exit 0
}

if ($isEmbed) {
  $etxt = $Prompt
  if ($File) {
    if (-not (Test-Path $File)) { Write-Error "文件不存在: $File"; exit 1 }
    $etxt = [IO.File]::ReadAllText($File, [Text.Encoding]::UTF8)
  }
  if ([string]::IsNullOrWhiteSpace($etxt)) {
    $piped0 = @($input)
    if ($piped0.Count -gt 0) { $etxt = ($piped0 | Out-String) }
  }
  if ([string]::IsNullOrWhiteSpace($etxt)) { Write-Error "embed 任务需要文本输入（-Prompt / -File / 管道）"; exit 1 }
  $embBody = @{ model = $Model; input = $etxt } | ConvertTo-Json -Depth 6 -Compress
  try {
    $r1 = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/embed" -Method Post `
            -Body ([Text.Encoding]::UTF8.GetBytes($embBody)) -ContentType "application/json" -TimeoutSec $TimeoutSec
  } catch {
    Write-Error ("embed 调用失败: " + $_.Exception.Message)
    exit 1
  }
  $vec = $r1.embeddings[0]
  if ($Stats) { Write-Host ("[dim {0}]" -f $vec.Count) -ForegroundColor DarkGray }
  Write-Output ($vec | ConvertTo-Json -Compress -Depth 3)
  exit 0
}

$body = $Prompt
if ($File) {
  if (-not (Test-Path $File)) { Write-Error "文件不存在: $File"; exit 1 }
  $body = [IO.File]::ReadAllText($File, [Text.Encoding]::UTF8)
}
if ([string]::IsNullOrWhiteSpace($body)) {
  $piped = @($input)
  if ($piped.Count -gt 0) { $body = ($piped | Out-String) }
}
if ([string]::IsNullOrWhiteSpace($body)) {
  Write-Error '没有输入。用法: llm.ps1 -Prompt "..." | -File x.txt | 管道'
  exit 1
}
if ($Instruction -and $Task -ne "classify") {
  $sysPrompt = $sysPrompt + " 任务说明：" + $Instruction
}

$payload = @{
  model    = $Model
  messages = @(
    @{ role = "system"; content = $sysPrompt },
    @{ role = "user";   content = $body }
  )
  stream   = $false
  think    = [bool]$Think
  options  = @{ num_predict = $MaxTokens; temperature = $Temperature }
}
$json  = ($payload | ConvertTo-Json -Depth 8 -Compress)
$bytes = [Text.Encoding]::UTF8.GetBytes($json)
$sw = [Diagnostics.Stopwatch]::StartNew()
try {
  $r = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/chat" -Method Post -Body $bytes -ContentType "application/json" -TimeoutSec $TimeoutSec
} catch {
  Write-Error ("调用失败: " + $_.Exception.Message + "  (服务在跑吗？$PSScriptRoot\start-ollama.cmd)")
  exit 1
}
$sw.Stop()

$text = $r.message.content
if ($text) { $text = $text.Trim() }
if ($Stats) {
  $tps = 0
  if ($r.eval_duration -gt 0) { $tps = $r.eval_count / ($r.eval_duration / 1e9) }
  Write-Host ("[{0} in / {1} out / {2:N1} tok/s / {3:N1}s]" -f $r.prompt_eval_count, $r.eval_count, $tps, $sw.Elapsed.TotalSeconds) -ForegroundColor DarkGray
}
if (-not $text -and $r.message.thinking) {
  $text = $r.message.thinking.Trim()
}
Write-Output $text
