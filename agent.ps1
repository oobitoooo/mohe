<#
.SYNOPSIS
  本地模型工具执行器：让 qwen / gemma 真的能读文件、查目录、跑只读命令。
.DESCRIPTION
  模型只会"说要调什么"，这个脚本负责真去执行、把结果喂回去、让它继续判断。
  默认只读模式，危险命令硬拦，每次执行前要确认。
.PARAMETER Prompt
  要做的事，自然语言。
.PARAMETER Model
  用哪个模型，默认 gemma-4-12b（工具调用更准）。
.PARAMETER Yolo
  跳过每次执行前的确认。
.PARAMETER MaxRounds
  最多来回几轮，默认 6。
.PARAMETER Full
  打开写操作（默认只有读）。
.EXAMPLE
  .\agent.ps1 "看看 . 目录里最大的文件是哪个"
.EXAMPLE
  .\agent.ps1 "读一下 $PSScriptRoot\serve.log 最后 20 行，总结有没有报错"
#>
param(
  [Parameter(Position = 0)][string]$Prompt,
  [string]$Model = "mimo-v2.6:9b",
  [switch]$Yolo,
  [int]$MaxRounds = 6,
  [switch]$Full
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8

$api = "http://127.0.0.1:11434/api/chat"
if ([string]::IsNullOrWhiteSpace($Prompt)) {
  Write-Host '用法: .\agent.ps1 "你要它做的事"'
  Write-Host '      加 -Yolo 跳过确认，加 -Full 允许写操作'
  return
}

# ---------- 工具定义 ----------
$tools = @(
  @{
    type = "function"
    function = @{
      name = "list_dir"
      description = "列出一个目录下的文件和子目录，含大小和修改时间"
      parameters = @{
        type = "object"
        properties = @{
          path = @{ type = "string"; description = "目录的绝对路径，例如 ." }
          recursive = @{ type = "boolean"; description = "是否递归子目录" }
        }
        required = @("path")
      }
    }
  },
  @{
    type = "function"
    function = @{
      name = "read_file"
      description = "读取一个文本文件的内容，可以只要开头或结尾若干行"
      parameters = @{
        type = "object"
        properties = @{
          path = @{ type = "string"; description = "文件的绝对路径" }
          lines = @{ type = "integer"; description = "要读多少行，默认 100" }
          tail = @{ type = "boolean"; description = "true 表示读最后几行而不是开头" }
        }
        required = @("path")
      }
    }
  },
  @{
    type = "function"
    function = @{
      name = "search_text"
      description = "在指定目录里按文件名或内容搜索，返回命中的文件和行"
      parameters = @{
        type = "object"
        properties = @{
          path = @{ type = "string"; description = "搜索起点目录" }
          pattern = @{ type = "string"; description = "要匹配的文本" }
          by_name = @{ type = "boolean"; description = "true 只搜文件名，默认搜内容" }
        }
        required = @("path", "pattern")
      }
    }
  },
  @{
    type = "function"
    function = @{
      name = "run_command"
      description = "执行一条只读的 PowerShell 命令，用于统计、排序、过滤等 list_dir 做不到的事。禁止任何写操作。输出请保持简洁，避免宽表格，直接用字符串拼接或 Format-List。"
      parameters = @{
        type = "object"
        properties = @{
          command = @{ type = "string"; description = "完整命令，例如 Get-ChildItem . -File | Sort-Object Length -Descending | Select-Object -First 3" }
        }
        required = @("command")
      }
    }
  }
)
if ($Full) {
  $tools += @{
    type = "function"
    function = @{
      name = "write_file"
      description = "把文本写入文件（会覆盖同名文件）"
      parameters = @{
        type = "object"
        properties = @{
          path = @{ type = "string"; description = "目标文件绝对路径" }
          content = @{ type = "string"; description = "要写入的完整内容" }
        }
        required = @("path", "content")
      }
    }
  }
}

# ---------- 安全闸 ----------
$dangerPatterns = @(
  'Remove-Item', 'rmdir', 'del ', 'erase ', 'rd ',
  'Format-Volume', 'Format-Disk', 'Clear-Disk', 'Initialize-Disk',
  'Set-Content', 'Add-Content', 'Out-File', 'New-Item',
  'Stop-Process', 'Start-Process', 'taskkill',
  'Set-ItemProperty', 'New-ItemProperty', 'reg add', 'reg delete',
  'Invoke-Expression', 'iex', 'Invoke-WebRequest', 'curl', 'wget',
  'Start-Service', 'Stop-Service', 'schtasks', 'net user',
  'takeown', 'icacls', 'cipher'
)
function Test-Danger($cmd) {
  foreach ($p in $dangerPatterns) {
    if ($cmd -match [regex]::Escape($p)) { return $p }
  }
  return $null
}

# ---------- 工具实现 ----------
function Invoke-Tool($name, $a) {
  switch ($name) {
    "list_dir" {
      $p = $a.path
      if (-not (Test-Path $p)) { return "路径不存在: $p" }
      $rec = $false
      if ($a.recursive) { $rec = [bool]$a.recursive }
      $items = Get-ChildItem -Path $p -Force -ErrorAction SilentlyContinue
      if ($rec) { $items = Get-ChildItem -Path $p -Recurse -Force -ErrorAction SilentlyContinue }
      $items = $items | Select-Object -First 200
      $rows = foreach ($it in $items) {
        if ($it.PSIsContainer) { "  [目录] {0}" -f $it.Name }
        else { "  {0,-46} {1,10} KB  {2}" -f $it.Name, [math]::Round($it.Length/1KB,1), $it.LastWriteTime.ToString("MM-dd HH:mm") }
      }
      return ("目录 $p 共 " + @($items).Count + " 项（最多列 200）:`n" + ($rows -join "`n"))
    }
    "read_file" {
      $p = $a.path
      if (-not (Test-Path $p)) { return "文件不存在: $p" }
      $n = 100
      if ($a.lines) { $n = [int]$a.lines }
      $file = Get-Item $p
      if ($file.Length -gt 2MB) { return "文件太大（{0:N1} MB），拒绝整份读取。改用 search_text 或指定更小的范围。" -f ($file.Length/1MB) }
      if ($a.tail) {
        $c = Get-Content -Path $p -Tail $n -Encoding UTF8 -ErrorAction SilentlyContinue
        return ("$p 最后 $n 行：`n" + ($c -join "`n"))
      } else {
        $c = Get-Content -Path $p -TotalCount $n -Encoding UTF8 -ErrorAction SilentlyContinue
        return ("$p 前 $n 行（共 {0} 行）：`n" -f (Get-Content $p -Encoding UTF8 | Measure-Object).Count) + ($c -join "`n")
      }
    }
    "search_text" {
      $p = $a.path
      $pat = $a.pattern
      if (-not (Test-Path $p)) { return "路径不存在: $p" }
      if ($a.by_name) {
        $hits = Get-ChildItem -Path $p -Recurse -Force -ErrorAction SilentlyContinue | Where-Object { $_.Name -like "*$pat*" } | Select-Object -First 40
        return ("按文件名匹配 `"$pat`" 命中 " + @($hits).Count + " 项：`n" + (($hits | ForEach-Object { "  " + $_.FullName }) -join "`n"))
      }
      $hits = Select-String -Path (Join-Path $p "*") -Pattern $pat -SimpleMatch -ErrorAction SilentlyContinue | Select-Object -First 40
      if (-not $hits) { return "没有找到 `"$pat`"" }
      $out = $hits | ForEach-Object { "  {0}:{1}: {2}" -f $_.Filename, $_.LineNumber, $_.Line.Trim() }
      return ("匹配 `"$pat`" 共 " + @($hits).Count + " 处（最多 40）：`n" + ($out -join "`n"))
    }
    "run_command" {
      $cmd = $a.command
      $bad = Test-Danger $cmd
      if ($bad) { return "拒绝执行：命令里含 `"$bad`"，只读模式不允许。" }
      try {
        $sb  = [scriptblock]::Create($cmd)
        $out = & $sb 2>&1 | Out-String -Width 200
      } catch {
        return ("命令执行出错: " + $_.Exception.Message)
      }
      $out = ($out -split "`n" | Where-Object { $_.Trim() -ne "" }) -join "`n"
      if ($out.Length -gt 6000) { $out = $out.Substring(0, 6000) + "`n...[输出截断]" }
      if (-not $out) { return "命令执行完成，无输出。" }
      return $out
    }
    "write_file" {
      if (-not $Full) { return "拒绝：当前是只读模式，不允许写文件。" }
      $p2 = $a.path
      [IO.File]::WriteAllText($p2, [string]$a.content, (New-Object System.Text.UTF8Encoding($false)))
      return "已写入 $p2（{0} 字节）" -f ([string]$a.content).Length
    }
    default { return "未知工具: $name" }
  }
}

# ---------- 主循环 ----------
function Chat($messages, $tools) {
  $b = @{ model = $Model; messages = $messages; stream = $false; think = $false; options = @{ temperature = 0 } }
  if ($tools) { $b["tools"] = $tools }
  $j = ($b | ConvertTo-Json -Depth 20 -Compress)
  return Invoke-RestMethod -Uri $api -Method Post -Body ([Text.Encoding]::UTF8.GetBytes($j)) -ContentType "application/json" -TimeoutSec 600
}

Write-Host ""
Write-Host ("模型 " + $Model + "   模式 " + $(if ($Full) { "可写" } else { "只读" }) + "   最多 " + $MaxRounds + " 轮") -ForegroundColor DarkGray
Write-Host ("任务: " + $Prompt) -ForegroundColor Cyan
Write-Host ""

$messages = New-Object System.Collections.ArrayList
[void]$messages.Add(@{ role = "user"; content = $Prompt })

for ($round = 1; $round -le $MaxRounds; $round++) {
  Write-Host ("--- 第 " + $round + " 轮 ---") -ForegroundColor DarkGray
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $r = Chat $messages $tools
  $sw.Stop()

  if (-not $r.message.tool_calls) {
    Write-Host ""
    Write-Host $r.message.content
    Write-Host ""
    Write-Host ("[完成 | " + $round + " 轮 | " + [math]::Round($sw.Elapsed.TotalSeconds,1) + "s]") -ForegroundColor DarkGray
    break
  }

  [void]$messages.Add($r.message)

  foreach ($tc in $r.message.tool_calls) {
    $name = $tc.function.name
    $argObj = $tc.function.arguments
    $argJson = ($argObj | ConvertTo-Json -Compress -Depth 6)
    Write-Host ("  → " + $name + " " + $argJson) -ForegroundColor Yellow

    $showCmd = $name
    if ($name -eq "run_command") { $showCmd = $argObj.command }
    elseif ($argObj.path) { $showCmd = $name + " " + $argObj.path }

    if (-not $Yolo) {
      $ans = Read-Host "    执行？回车确认 / 输入 n 跳过"
      if ($ans -eq "n") {
        [void]$messages.Add(@{ role = "tool"; content = "用户拒绝执行这一步。" })
        continue
      }
    }

    $result = Invoke-Tool $name $argObj
    $preview = $result
    if ($preview.Length -gt 300) { $preview = $preview.Substring(0,300) + " ...[共 " + $result.Length + " 字符]" }
    Write-Host ("    " + ($preview -replace "`n", "`n    ")) -ForegroundColor DarkGray

    [void]$messages.Add(@{ role = "tool"; content = $result })
  }
}
