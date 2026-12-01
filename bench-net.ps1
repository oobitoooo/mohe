# 并发压测：找 R2 的上限，并测「R2 + hf-mirror 双源并行」能否突破单源限制
# 注意：-Levels 必须传字符串（"32,48"），不能传 32,48 —— -File 模式下数组会被拼成单个字符串
param([string]$Levels = "32,48", [int]$ChunkMB = 2)

$ErrorActionPreference = "Continue"
$CURL = "C:\Windows\System32\curl.exe"
$BLOBS = "$PSScriptRoot\models\blobs"
$MANI = "$PSScriptRoot\models\manifests-v2\ollama.com\library"
$UA = "ollama/0.40.18"
$MAXPAR = 96

# 把 "32,48,64" 拆成整数数组，并过滤非法值
$levelsArr = @()
foreach ($x in ($Levels -split "[,\s]+")) {
  $v = 0
  if ([int]::TryParse($x.Trim(), [ref]$v) -and $v -gt 0 -and $v -le $MAXPAR) { $levelsArr += $v }
}
if (-not $levelsArr.Count) { Write-Host "没有合法的并发档位（1..$MAXPAR）"; exit 1 }
Write-Host ("将测档位: " + ($levelsArr -join ", ") + "  分片 ${ChunkMB}MiB")

$m = Get-Content "$MANI\glm-4.7-flash\q4_K_M" -Raw -Encoding UTF8 | ConvertFrom-Json
$digest = $m.layers[0].digest
$size = [int64]$m.layers[0].size

$hdr = & $CURL -sS -o NUL -D - --max-time 25 -A $UA "https://registry.ollama.ai/v2/library/glm-4.7-flash/blobs/$digest" 2>&1
$signed = ($hdr | Select-String -Pattern "^location:") | ForEach-Object { ($_.Line -replace "^location:\s*","").Trim() }
if (-not $signed) { Write-Host "拿不到预签名地址"; exit 1 }
Write-Host ("blob: {0:N0} B | 预签名 OK" -f $size)

function Run-Parallel($N, $url, $tag) {
  if ($N -lt 1 -or $N -gt $MAXPAR) { Write-Host "  跳过非法并发 $N"; return @{ mb = 0; sec = 1; rate = 0 } }
  $dir = Join-Path $env:TEMP ("pt_" + $tag + "_" + $N)
  if (Test-Path $dir) { Get-ChildItem $dir -Filter "*.bin" -EA SilentlyContinue | Remove-Item -Force }
  else { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
  $CH = [int64]$ChunkMB * 1MB
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $procs = @()
  for ($i = 0; $i -lt $N; $i++) {
    $s = [int64]$i * $CH; $e = $s + $CH - 1
    $procs += Start-Process -FilePath $CURL -PassThru -WindowStyle Hidden -ArgumentList @(
      "-sS","-L","-o",(Join-Path $dir ("p{0:d4}.bin" -f $i)),"-r","$s-$e","--max-time","150","-A","Mozilla/5.0",$url)
  }
  $procs | Wait-Process -Timeout 170 -EA SilentlyContinue
  $sw.Stop()
  $total = (Get-ChildItem $dir -Filter "*.bin" -EA SilentlyContinue | Measure-Object Length -Sum).Sum
  $sec = $sw.Elapsed.TotalSeconds
  Get-ChildItem $dir -Filter "*.bin" -EA SilentlyContinue | Remove-Item -Force
  Remove-Item $dir -Force -EA SilentlyContinue
  return @{ mb = $total/1MB; sec = $sec; rate = ($total/1MB)/$sec }
}

Write-Host "`n=== 单源 R2 ==="
foreach ($n in $levelsArr) {
  $r = Run-Parallel $n $signed "r2"
  Write-Host ("  {0,3} 路 : {1,7:N1} MB / {2,5:N1}s = {3,5:N2} MB/s  ({4:N0} Mbps)" -f `
    $n, $r.mb, $r.sec, $r.rate, ($r.rate * 8))
}

Write-Host "`n=== 双源并行：R2 32 路 + hf-mirror 16 路 ==="
$hf = "https://hf-mirror.com/ibm-granite/granite-4.2-8b-GGUF/resolve/main/granite-4.2-8b-Q4_K_M.gguf"
$dir = Join-Path $env:TEMP "pt_dual"
if (Test-Path $dir) { Get-ChildItem $dir -Filter "*.bin" -EA SilentlyContinue | Remove-Item -Force }
else { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
$CH = 2MB
$sw = [Diagnostics.Stopwatch]::StartNew()
$procs = @()
for ($i = 0; $i -lt 32; $i++) {
  $s = [int64]$i * $CH; $e = $s + $CH - 1
  $procs += Start-Process -FilePath $CURL -PassThru -WindowStyle Hidden -ArgumentList @(
    "-sS","-L","-o",(Join-Path $dir ("a{0:d3}.bin" -f $i)),"-r","$s-$e","--max-time","150","-A","Mozilla/5.0",$signed)
}
for ($i = 0; $i -lt 16; $i++) {
  $s = [int64]$i * $CH; $e = $s + $CH - 1
  $procs += Start-Process -FilePath $CURL -PassThru -WindowStyle Hidden -ArgumentList @(
    "-sS","-L","-o",(Join-Path $dir ("b{0:d3}.bin" -f $i)),"-r","$s-$e","--max-time","150","-A","Mozilla/5.0",$hf)
}
$procs | Wait-Process -Timeout 170 -EA SilentlyContinue
$sw.Stop()
$total = (Get-ChildItem $dir -Filter "*.bin" -EA SilentlyContinue | Measure-Object Length -Sum).Sum
$sec = $sw.Elapsed.TotalSeconds
Get-ChildItem $dir -Filter "*.bin" -EA SilentlyContinue | Remove-Item -Force
Remove-Item $dir -Force -EA SilentlyContinue
$rate = ($total/1MB)/$sec
Write-Host ("  合计   : {0,7:N1} MB / {1,5:N1}s = {2,5:N2} MB/s  ({3:N0} Mbps)" -f ($total/1MB), $sec, $rate, ($rate * 8))

Write-Host "`n17.71 GiB 预计:"
Write-Host ("  按 8.1 MB/s  : {0:N0} 分钟" -f (18134/8.1/60))
Write-Host ("  按 12.5 MB/s : {0:N0} 分钟" -f (18134/12.5/60))
