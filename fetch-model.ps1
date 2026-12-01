# 分片下载 ollama blob —— 滑动窗口版
# 始终保持 $PAR 个 curl 在跑，完成一个立即补位，不在批次间空转
param(
  [Parameter(Mandatory=$true)][string]$ManifestPath,
  [Parameter(Mandatory=$true)][string]$ModelName,
  [Parameter(Mandatory=$true)][string]$ModelTag,
  [int]$Par = 32,
  [int]$ChunkMB = 4
)

$ErrorActionPreference = "Stop"
$CURL  = "C:\Windows\System32\curl.exe"
$BLOBS = "$PSScriptRoot\models\blobs"
$MANI  = "$PSScriptRoot\models\manifests-v2\ollama.com\library"
$UA    = "ollama/0.40.18"
$REG   = "https://registry.ollama.ai"

$m = Get-Content $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
$items = @()
$items += [pscustomobject]@{ Digest = $m.config.digest; Size = [int64]$m.config.size; Kind = "config" }
$idx = 0
foreach ($l in $m.layers) {
  $items += [pscustomobject]@{ Digest = $l.digest; Size = [int64]$l.size; Kind = "layer$idx" }
  $idx++
}

function Get-SignedUrl($digest) {
  $hdr = & $CURL -sS -o NUL -D - --max-time 20 -A $UA "$REG/v2/library/$ModelName/blobs/$digest" 2>&1
  return (($hdr | Select-String -Pattern "^location:") | ForEach-Object { ($_.Line -replace "^location:\s*","").Trim() })
}

function Download-Blob($digest, $size) {
  $hex  = $digest -replace "^sha256:",""
  $dest = Join-Path $BLOBS "sha256-$hex"

  if ((Test-Path $dest) -and ((Get-Item $dest).Length -eq $size)) {
    Write-Host ("  [skip] 已存在 {0:N1} MiB" -f ($size/1MB)); return $true
  }
  Get-ChildItem $BLOBS -Filter "sha256-$hex-partial*" -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue

  $signed = Get-SignedUrl $digest
  if (-not $signed) { Write-Host "  [FAIL] 无预签名地址"; return $false }

  if ($size -lt 1048576) {
    & $CURL -sS -o $dest --max-time 60 -A $UA $signed 2>&1 | Out-Null
    if ((Test-Path $dest) -and ((Get-Item $dest).Length -eq $size)) { Write-Host "  [ok] 小文件"; return $true }
    Write-Host "  [FAIL] 小文件"; return $false
  }

  $CHUNK = [int64]$ChunkMB * 1MB
  $n = [int][Math]::Ceiling($size / $CHUNK)
  $tmp = Join-Path $env:TEMP ("sliding_" + $hex.Substring(0,12))
  if (Test-Path $tmp) { Get-ChildItem $tmp -Filter "*.bin" -EA SilentlyContinue | Remove-Item -Force }
  else { New-Item -ItemType Directory -Path $tmp -Force | Out-Null }

  Write-Host ("  {0:N1} MiB / {1} 片 × {2} MiB / 窗口 {3}" -f ($size/1MB), $n, $ChunkMB, $Par)
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $running = @{}
  $next = 0
  $lastReport = -999

  while ($next -lt $n -or $running.Count -gt 0) {
    # 补满窗口
    while ($running.Count -lt $Par -and $next -lt $n) {
      $i = $next; $next++
      $s = [int64]$i * $CHUNK
      $e = [Math]::Min($s + $CHUNK - 1, $size - 1)
      $out = Join-Path $tmp ("p{0:d5}.bin" -f $i)
      $running[$i] = Start-Process -FilePath $CURL -PassThru -WindowStyle Hidden -ArgumentList @(
        "-sS","-o",$out,"-r","$s-$e","--max-time","300","--retry","2","--retry-delay","1","-A",$UA,$signed)
    }
    # 回收已完成的
    foreach ($k in @($running.Keys)) {
      if ($running[$k].HasExited) { $running.Remove($k) }
    }
    # 每 20 秒报一次
    $el = [int]$sw.Elapsed.TotalSeconds
    if ($el - $lastReport -ge 20) {
      $got = (Get-ChildItem $tmp -Filter "*.bin" -EA SilentlyContinue | Measure-Object Length -Sum).Sum
      $rate = if ($el -gt 0) { ($got/1MB)/$el } else { 0 }
      $eta  = if ($rate -gt 0) { [math]::Round((($size - $got)/1MB)/$rate/60,0) } else { 0 }
      Write-Host ("    {0:N0}/{1:N0} MiB  {2:N2} MB/s  活动 {3}  剩余约 {4} 分" -f ($got/1MB), ($size/1MB), $rate, $running.Count, $eta)
      $lastReport = $el
    }
    Start-Sleep -Milliseconds 120
  }

  # 校验分片
  $bad = @()
  for ($i = 0; $i -lt $n; $i++) {
    $s = [int64]$i * $CHUNK
    $want = [Math]::Min($s + $CHUNK, $size) - $s
    $p = Join-Path $tmp ("p{0:d5}.bin" -f $i)
    if (-not (Test-Path $p) -or (Get-Item $p).Length -ne $want) { $bad += $i }
  }
  if ($bad.Count -gt 0) {
    Write-Host ("  [补下] {0} 片缺损" -f $bad.Count)
    foreach ($i in $bad) {
      $s = [int64]$i * $CHUNK
      $e = [Math]::Min($s + $CHUNK - 1, $size - 1)
      $out = Join-Path $tmp ("p{0:d5}.bin" -f $i)
      & $CURL -sS -o $out -r "$s-$e" --max-time 300 --retry 3 -A $UA $signed 2>&1 | Out-Null
    }
  }

  Write-Host "    拼接 ..."
  if (Test-Path $dest) { Remove-Item $dest -Force }
  $fs = [IO.File]::Create($dest)
  try {
    $buf = New-Object byte[] (4MB)
    for ($i = 0; $i -lt $n; $i++) {
      $p = Join-Path $tmp ("p{0:d5}.bin" -f $i)
      if (Test-Path $p) {
        $in = [IO.File]::OpenRead($p)
        try {
          while (($read = $in.Read($buf, 0, $buf.Length)) -gt 0) { $fs.Write($buf, 0, $read) }
        } finally { $in.Close() }
      }
    }
  } finally { $fs.Close() }
  Get-ChildItem $tmp -Filter "*.bin" -EA SilentlyContinue | Remove-Item -Force -EA SilentlyContinue
  Remove-Item $tmp -Force -EA SilentlyContinue

  $final = (Get-Item $dest).Length
  if ($final -ne $size) { Write-Host ("  [FAIL] 大小 {0} != {1}" -f $final, $size); return $false }
  Write-Host ("  [ok] {0:N1} MiB / {1:N1}s" -f ($final/1MB), $sw.Elapsed.TotalSeconds)
  return $true
}

Write-Host "===== $ModelName`:$ModelTag  (窗口 $Par × $ChunkMB MiB) ====="
foreach ($it in $items) {
  Write-Host ("-> {0} {1:N0} B" -f $it.Kind, $it.Size)
  if (-not (Download-Blob $it.Digest $it.Size)) { Write-Host "ABORT"; exit 1 }
}

$target = Join-Path $MANI "$ModelName\$ModelTag"
$dir = Split-Path $target -Parent
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
if ((Resolve-Path $ManifestPath).Path -ne $target) { Copy-Item $ManifestPath $target -Force }
Write-Host "manifest -> $target"
Write-Host "DONE"
