# 墨匣（mohe）

[![syntax](https://github.com/oobitoooo/mohe/actions/workflows/lint.yml/badge.svg)](https://github.com/oobitoooo/mohe/actions/workflows/lint.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> 一台机器上的本地大模型，带联网检索和本机执行。

Ollama 便携版 + 自写 Web UI，拆成三个组件：

| 组件 | 干什么 |
|---|---|
| **墨匣** | 收着模型。7 个按场景选，12GB 显存跑满，双击即用 |
| **墨铎** | 出去取网页。五引擎合并（360 → 必应 → 百度 → 必应 RSS → DDG），中文查询带保护符，bigram 过滤相关性，自写正文抽取器 |
| **墨役** | 替你在本机动手。21 个工具，白名单 / 黑名单 / 备份 / 审计四道关 |

鉴权与暴露面控制已经抽成独立库：[moshuan](https://github.com/oobitoooo/moshuan)。

---

## 快速开始

**要求**：Windows 10/11，NVIDIA 显卡 12GB 显存以上（8GB 能跑小模型），30GB 磁盘。

```powershell
# 1. 解压到一个目录（例如 D:\mohe），下文用 <root> 指代这个目录
# 2. 装 Ollama 便携版到 <root>\ollama
.\setup.ps1

# 3. 拉模型，按显存挑，别全拉
ollama pull qwen3.5-9b

# 4. 启动
.\launch-ui.ps1
```

浏览器打开 `http://127.0.0.1:8765`。

要做桌面图标：右键 `launch-ui.ps1` → 发送到 → 桌面快捷方式，再把图标换成 `ui\icon.ico`。

命令行也能用：

```powershell
.\llm.ps1 "用一句话解释什么是 KV cache"
.\agent.ps1 "看看 <root> 目录里最大的文件是哪个"
```

---

## 测试环境

下面所有数字都在 RTX 5070 Ti Laptop（12GB）+ Ryzen 9 8945HX + 31.2GB，Windows 11 上实测，
不是抄 benchmark 抄来的。

---

## 一、装了什么

| 组件 | 位置 | 说明 |
|---|---|---|
| Ollama 0.40.18 | `<root>\ollama\` | 便携版，解压即用，不写注册表 |
| 模型文件 | `<root>\models\` | 通过 `OLLAMA_MODELS` 指定，不占 C 盘 |
| qwen3.5-9b | 6.6 GB | Q4_K_M，中文知识与事实问答 |
| gemma-4-12b | 7.3 GB | Q4_K_M，代码，但爱编细节 |
| mimo-v2.6 | 6.1 GB | Q4_K_M，Qwen3.5-9B 蒸馏而来，工具调用明显强 |
| bonsai-2 | 7.7 GB | Q2_0，26.9B 三值权重，全塞显存，知识不崩 |
| lfm2.5 | 5.2 GB | Q4_K_M，8.5B/1B 激活，速度最快但数学不可用 |
| glm-ocr | 1.8 GB | Q8_0，0.9B，文档 OCR |
| embeddinggemma-2 | 303 MB | 270M，768 维向量，文本+图片 |

CUDA 后端 `cuda_v13`，compute capability 12.0，驱动 617.42。Ollama 报告可用显存 10.8 GiB。

前五个是对话模型，按场景选（见第四节）；后两个不参与对话，只补 OCR 和检索，可以和任意主模型同时驻留。

---

## 二、性能基准

### 上下文长度对速度的影响

**qwen3.5-9b**

| 上下文 | 输入 tok | 预填充 tok/s | 首字延迟 | 生成 tok/s |
|---|---|---|---|---|
| 一句话 | 30 | 158 | 3.74s（含加载） | 67.8 |
| 1.8K | 1,791 | 2,519 | 0.71s | 74.9 |
| 9K | 8,826 | 3,879 | 2.28s | 66.5 |
| 18K | 17,619 | 5,434 | 3.25s | 63.9 |
| 29K | 28,171 | 7,286 | 3.87s | 66.6 |

**gemma-4-12b**

| 上下文 | 输入 tok | 预填充 tok/s | 首字延迟 | 生成 tok/s |
|---|---|---|---|---|
| 一句话 | 30 | 159 | 4.98s（含加载） | 46.2 |
| 1.8K | 1,794 | 1,714 | 1.05s | 56.2 |
| 9K | 8,829 | 2,412 | 3.66s | 49.9 |
| 18K | 17,622 | 3,500 | 5.04s | 48.7 |
| 29K | 28,174 | 4,143 | 6.80s | 45.5 |

**三个要点**

预填充随长度暴涨（qwen 从 158 到 7,286 tok/s）源于 GPU 利用率。短 prompt 时固定开销占主导，长 prompt 时开销被摊薄。所以处理 3 万字并不比回答一句话慢多少。

生成速度几乎不随上下文衰减，波动在 10% 以内。原因是两个模型都用混合注意力：qwen 32 层里 24 层是 GDN 线性注意力，gemma 48 层里 40 层是 1024 窗口的滑窗。聊到第 50 轮，出字速度和第一轮一样。

长上下文场景 qwen 优势最大：28K 时预填充快 1.76 倍，首字延迟少 3 秒。

### 显存

| 模型 | 驻留占用 | 上下文 |
|---|---|---|
| qwen3.5-9b | 7,475 MiB | 32768 |
| gemma-4-12b | 8,531 MiB | 32768 |

gemma 跑满 28K 上下文后总占用 8,498 MiB，还剩 3.7GB。它的 KV 只要 8 KiB/token（全局层 KV 头压到 1、K/V 合一），开到 128K 也只多占 1GB 左右。qwen 是 32 KiB/token，128K 要 4GB，塞不下。

### 各模型的上下文上限（2026-11-27 实测）

判定标准是 `/api/ps` 里 `size_vram == size`（全部层在 GPU），再上一档就掉到 8x% 在 GPU 就算到顶。

| 模型 | 32K 时占用 | 最大可用 ctx | 上限时占用 | 特征 |
|---|---|---|---|---|
| qwen3.5-9b | 6.17 GiB | **96K** | 8.23 GiB | 32 KiB/token，128K 掉到 92% GPU |
| gemma-4-12b | 7.29 GiB | **128K** | 7.39 GiB | 滑窗层，32K→128K 只涨 0.1 GiB |
| mimo-v2.6 | 6.12 GiB | **96K** | 8.19 GiB | 同 qwen3.5 架构，KV 开销一致 |
| lfm2.5 | 5.34 GiB | **128K** | ~6.5 GiB | 实测 256K 也不溢出，但原生上限 125K |
| bonsai-2:27b | 9.33 GiB | **32K** | 9.33 GiB | 权重已占 8.4GB，49K 就 85% GPU |

两个反直觉的地方：

- **gemma 的 KV 几乎不涨**。32K 到 128K，占用从 7.29 只到 7.39 GiB。滑窗注意力（1024 窗口）把 KV 压得很死，所以它反而能开最大上下文。
- **bonsai 只能是 32K**。26.9B 权重已经吃掉 8.4 GB，剩下 3 GB 显存塞不下更大的 KV。

墨匣已按这张表自动设置 `num_ctx`（`ctxFor()`），底部预算条也按当前模型显示上限（`0 / 96K`、`0 / 128K` 这样）。调试时可用 `?model=模型名` 强制指定，一次开一个窗口就能看到不同预算。

### 加载时间

冷加载（模型不在显存，从磁盘读）：qwen 3.55s，gemma 4.79s。
这是文件缓存命中的数字。缓存被挤掉时（比如先加载了另一个大模型），冷加载退到 36 秒左右。

---

## 三、能力画像

三轮实测得出的结论，不是看 benchmark 数字推的。

### 创意写作 · 打平

同一批中文任务，两个模型都写得出东西。风格不同：

- gemma 偏概念化、结构感强，喜欢一次给三个方向再反问细节
- qwen 偏画面感、意象更密，一般直接交付

### 事实知识 · qwen 明显强

10 道冷门知识题，qwen 7 对 3 完胜。gemma 的错误集中在具体名称、年代、人物、篇名，而且答得很自信：

| 题 | gemma 的答案 | 实际 |
|---|---|---|
| 《营造法式》作者 | 「一个叫营造法式的匿名作者」 | 李诫 |
| 竹林七贤最小者 | 嵇康，还编了 4 个不存在的人 | 王戎 |
| 七月流火出处 | 小雅·七月，说流火指流星 | 豳风，大火星西沉 |

它的语言能力不弱，知识库不牢。像一个文笔很好、记性差、又不好意思说不知道的人。

### 技术概念 · 各有小错

BBR、Redis 持久化、隔离级别这类，两个都有对有错。值得记一笔的是第 6 题：问「标准 SQL 里避免幻读的最低隔离级别」，qwen 直接答「可重复读」（错），gemma 答「可重复读，但这是 MySQL InnoDB 的实现，SQL-92 标准答案是可串行化」。它识别出了标准与实现的差异。

### 代码与工具调用 · gemma 强

LiveCodeBench v6 上 gemma 72.0、qwen 65.6。实测给两个模型定义同一组工具让它们选，qwen 写的命令需要人工修改，gemma 一次写对。

### 视觉 · gemma 省一半以上 token

同一张 1024px 图片：qwen 吃 1,053 token / 21.5 秒，gemma 吃 472 token / 15.7 秒。gemma 的视觉编码器效率高一倍多，描述也更准。

### 速度 · qwen 快 37–46%

生成速度 qwen 约 66 tok/s，gemma 约 48 tok/s。

---

## 四、怎么用

### 选哪个模型

| 场景 | 用它 | 实测速度 | 理由 |
|---|---|---|---|
| 日常问答 / 知识 | bonsai-2 | 37–43 tok/s | 26.9B 全在 GPU，知识题 4/4，输出比 9B 细 |
| 要快 | qwen3.5-9b | 66–87 tok/s | 同知识水平，快一倍 |
| agent / 工具调用 | mimo-v2.6 | 67–87 tok/s | 多步规划直接给对命令，诊断准确，会写修法 |
| 代码 | gemma-4-12b | 38–58 tok/s | LiveCodeBench 72.0，但事实题会编 |
| 长文生成 | lfm2.5 | 204–270 tok/s | 速度碾压，但数学不可用、中文不地道 |
| 截图转文字 | glm-ocr | 305 tok/s | 专职 OCR，比让视觉模型描述准 |
| 会话检索 | embeddinggemma-2 | — | 768 维向量 |

同题实测（2026-11-27，同一批 prompt）：

| 题 | bonsai-2 | qwen3.5-9b | gemma-4-12b | lfm2.5 |
|---|---|---|---|---|
| 营造法式作者 | 李诫 ✅ | 李诫 ✅ | 陈嘉嘉 ❌ | 徐永安 ❌ |
| 竹林七贤最小 | 王戎 ✅ | 王戎 ✅ | 嵇康 ❌ | 弃答 |
| 3x−7=20 | 9 ✅ | 9 ✅ | 9 ✅ | −13/3 ❌ |
| 光速 km/s | 299792 ✅ | 300000 | — | — |
| 代码修复 | 问题+两种修法带代码 | 一句话，没代码 | — | 问题+修法 |

**速度分水岭是「权重能否全塞进 12GB 显存」，不是参数量。**

- 全塞（≤11 GB）：30–270 tok/s
- 溢出到内存：4–10 tok/s

实测佐证：17 GB 的 Inkling 2 Mini 在 5070 12GB 上只有 10 t/s；同款 5070 Ti Laptop 跑 8.31 GB 的 27B 有 31.6 t/s。所以选模型先看体积，再看能力。

### 界面

双击桌面「墨匣」。会自动拉起服务和静态页面，用应用模式打开窗口（无地址栏）。

界面能力分三块：

- 对话：会话管理、模型切换、思考开关、温度调节、Markdown 渲染、代码复制、表格渲染
- 输入：图片粘贴与拖入、文本文件拖入、系统提示词
- 管理：上下文计量、对话压缩、并排对比、导出 Markdown、备份与恢复

**界面用词对照**（2026-11-29 起按钮换成雅号，白话见下；鼠标停一下也有解释）

| 雅号 | 白话 | 位置 |
|---|---|---|
| 开卷 | 新对话 | 侧栏 |
| 语义寻卷 | 语义搜索对话 | 侧栏搜索框 |
| 键谱 | 快捷键一览 | 侧栏 |
| 藏 / 取 / 掩匣 | 备份 / 恢复 / 退出 | 侧栏底部 |
| 训示 | 系统提示词（设定） | 顶栏 |
| 录 | 导出 Markdown | 顶栏 |
| 撮要 | 把早期对话压成摘要 | 顶栏 |
| 衡 | 两个模型并排对比 | 顶栏 |
| 火候 | 温度（0–3.0） | 顶栏胶囊 |
| 抄 / 再拟 | 复制 / 重新生成 | 消息下方 |
| 展卷 / 敛卷 | 展开全文 / 收起长文 | 长消息上方 |
| 到底 | 跳到这条末尾 | 长消息上方 |

**火候五档**（墨分五色：焦浓重淡清，越浓越确定，越淡越发散）

| 墨色 | 温度 | 用途 |
|---|---|---|
| 焦墨 | 0–0.3 | 代码、提取、事实问答 |
| 浓墨 | 0.4–0.7 | 日常对话 |
| 重墨 | 0.8–1.2 | 创意写作 |
| 淡墨 | 1.3–2.0 | 想要意外的措辞 |
| 清墨 | 2.1–3.0 | 修辞放飞，可能失控（胶囊会变橙色） |

### 墨铎（联网检索）

> 「匣藏墨于内，铎采言于外」——墨匣收着本地模型，墨铎负责出去把网页采回来。
> 名字出自《尚书·胤征》：「每岁孟春，遒人以木铎徇于路。」遒人摇铎沿路采言，跟「检索→抓正文→塞进上下文」是同一件事。

本地模型本身没网。`<root>\webgate.py`（墨铎）在 8765 上同时干三件事：端静态页面、把模型调用反向代理到 Ollama（`/ollama/*`，页面不再直连 11434）、提供检索接口。页面顶栏的
**墨铎·静 / 墨铎·鸣 / 墨铎·驰** 点一下切一档，状态存在 localStorage，刷新不丢。

一次墨铎问答的流程：择词 → 振铎搜网页 → 采正文 → 按预算入匣（上下文）→ 生成 → 回答底下挂出处。

| 档 | 按钮 | 检索词 | 搜/读 | 注入字数 | 额外耗时 |
|---|---|---|---|---|---|
| 静 | 墨铎·静 | 不出门 | — | — | 0 |
| 鸣 | 墨铎·鸣 | 短句直接用原句，长问句先让模型拆 1–3 条 | 6 条 / 3 篇 | ≈7000 | 检索 1.5–10s |
| 驰 | 墨铎·驰 | 总是先拆检索词 | 10 条 / 6 篇 | ≈16000 | 检索 5–17s |

接口（纯标准库，同源免 CORS；除 `/api/health` 外都要带 `X-Mozha-Token`，详见第四节「网关鉴权」）：

```
GET  /api/health    {"ok":true,...}
POST /api/research  {"q":"问题","depth":1,"queries":["可选词"],"urls":["可选直链"]}
POST /api/read      {"url":"https://...","max":4000}
POST /api/engines   各引擎连通性自检
```

搜谁：360 打头（中文相关度最好，结果块里直接带 `data-mdurl` 真地址），不够再补百度（要先访问首页拿
BAIDUID，再跟一次 `/link?url=` 跳转）、必应 HTML / 必应 RSS；DDG 和 Google 在本机超时，留作末位备用。

**中文查询必须加保护符**。必应中国索引对不带引号的多词中文查询会拆词后只认第一个词：

```
国产开源大模型 有哪些        → 国产影视 / 91国内在线（垃圾）
"国产开源大模型"            → DeepSeek、Qwen、GLM 生态全景、排行榜（正确）
国产+开源+大模型            → 同上
```

所以 `_query_variants()` 会先删设问虚词（有哪些/值得/名字/时间…），再给中文短语加引号或用 `+` 连接，
按核心词命中率挑最好的一版。别把引号去掉——去掉就会退化。

自检引擎：`POST /api/engines`，探针是中文多词 `国产开源大模型`，返回 `ok / degraded / empty`
（以前探针是英文 `ollama`，永远显示 ok，把中文退化全盖住了）。

防污染三件事：检索词删设问虚词（「有哪些/值得/怎么」会让引擎把整句当实体）、命中结果按查询词的
bigram 覆盖率打分、正文再算一次覆盖，低于 0.12 的离题页直接丢弃不占预算。被 403 / 连接重置的站点
（知乎、百度百科、deepseekdocs）算抓取失败，不占名额，内部会继续往下抓补位。

后台服务：

```powershell
# 启动（幂等；已在跑就只开窗口）
<root>\launch-ui.ps1
# 只重启网关
Get-NetTCPConnection -LocalPort 8765 -State Listen | ForEach-Object { Stop-Process -Id $_.OwningProcess }
Start-Process $py -ArgumentList "<root>\webgate.py","8765" -WindowStyle Hidden
# 日志
<root>\webgate.err.log
```

### 命令行

```powershell
<root>\ollama\ollama.exe run qwen3.5-9b:latest
<root>\ollama\ollama.exe ps          # 看谁在显存里
<root>\ollama\ollama.exe stop qwen3.5-9b   # 立刻腾显存
```

### 给脚本和 agent 用

```powershell
# 单次调用，输出纯答案
<root>\llm.ps1 -Prompt "短问题"
<root>\llm.ps1 -File 日志.txt -Task summarize
<root>\llm.ps1 -File 报告.md -Task extract -Instruction "提取所有金额"

# 预设任务
# summarize extract translate en2zh zh2en classify rewrite clean

# 让它自己查文件、跑只读命令
<root>\agent.ps1 "看看 <root> 目录里最大的文件"
<root>\agent.ps1 "读 serve.err.log 最后 40 行，找 WARN 和 ERROR" -Yolo
```

`agent.ps1` 默认每次执行前问你一句，回车才跑，命令黑名单拦写操作。加 `-Yolo` 跳过确认，加 `-Full` 才允许写文件。

### 墨役（让界面里的模型直接动手）

命令行有 `agent.ps1`，界面对应的是**墨役**：顶栏「墨役·关 / 墨役·开」，开了之后本地模型能读写文件、跑命令，
**每个动作先在对话里出一张卡，你点「允许」才执行**（点「本会话允许 write_file」就这个工具不再问）。

一次墨役回答的流程：模型提动作 → 卡片等你点头 → 网关执行 → 结果回灌 → 模型判断下一步，最多 8 轮。
步骤卡留在回答里，重开对话能看到它当时动了什么（工具名、参数摘要、结果、成败）。

**21 个工具**（以 `GET /api/agent/config` 返回的 `tools` 为准，改代码后先看它再改这里）

| 类别 | 工具 | 说明 |
|---|---|---|
| 文件 | `list_dir` `read_file` `write_file` `edit_file` `search_text` | `edit_file` 是精确替换，原文出现多次默认拒绝，避免误伤 |
| 执行 | `run_cmd` `run_python` | PowerShell / Python，非交互，超时 60s，输出截断 8KB |
| 后台 | `run_bg` `bg_list` `bg_kill` | 起本地服务器/watcher 用 `run_bg`，别用 `run_cmd`（同步，60s 被杀） |
| 自检 | `port_check` `http_probe` `check_page` | 端口通 → HTTP 200 → 真渲染，三级校验；HTTP 200 只能证明服务器活着 |
| 网络 | `web_fetch` | 复用墨铎的正文抽取 |
| 桌面（手） | `open_url` `shot` `ui_key` `window_list` | 自己开浏览器、截图、给活动窗口发白名单按键、列窗口 |
| 移植自插件 | `wd_scan` `mem_recall` `mem_remember` | 见下 |

**四档权限**（点顶栏「墨役」循环切换，状态记在 localStorage）

四档按「役」的授权层级命名（点顶栏循环：歇→循→禀→专）：

| 档 | 按钮 | 行为 |
|---|---|---|
| **歇**（默认） | 墨役·歇 | 役歇了，只说话不动手；后端也会拒绝 `/api/agent/tool` |
| 循 | 墨役·循 | 循例自办：读写文件、跑命令、起服务、开浏览器都不问；**只有异常动作弹确认** |
| 禀 | 墨役·禀 | 凡事先禀：每个动作都等你点「允许」 |
| 专 | 墨役·专（标红） | 专断：连危险动作也不问，只在审计里留痕 |

「危险」的判定在 `needAsk()`：命令/代码里命中 43 条正则之一（删除类 `remove-item`/`rm -rf`/`del`/`rmdir`、
`format`/`diskpart`、注册表 `reg add`/`bcdedit`/`schtasks`、服务 `sc create`/`new-service`、防火墙 `netsh`、
提权 `takeown`/`icacls`/`runas`、仓库 `git push`/`reset --hard`/`clean -f`、下载执行 `iex`/`DownloadString`、
以及 Python 里 `shutil.rmtree`/`os.remove`/`subprocess`/`os.system`），或写文件的目标路径不在白名单内。
实测 24 条命令全部判定正确：`python -m http.server` / `npm run dev` / `git status` / `pip list` 不问；
`del /f` / `format` / `git push` / `reg add` / `iex ... DownloadString` / `shutil.rmtree` 必问。

自动放行的步骤卡会在对话里留痕（蓝边 + 「自动放行（自动）」），回看能分清哪些是它自己批的；
审计里也带 `approve: auto|user`。

**四道关**

1. **白名单**：只认 `<root>\work`、`D:\notes`、DSH 工作区；`C:\Windows`、`Program Files`、`ProgramData`、`.ssh`、`AppData` 在 denylist
2. **黑名单**：自带危险模式 + **直接并入 `~/.dsh/risk-gate/policy.json` 的 R1/R2/R3/R6/R7**，和 DSH 自己的闸门口径一致
   （所以 `git push`、`Remove-Item -Recurse`、`reg add`、`iex` 这类在墨役里同样被拒）
3. **备份**：写/改之前自动复制到 `<root>\.backup\<时间戳>\`，结果里返回备份路径
4. **审计**：每条动作写 `<root>\agent-audit.jsonl`（工具、参数、成败、耗时、字符数）

**配置**：首次启动生成 `<root>\agent-config.json`，改完热读不用重启。

```json
{
  "allowed_roots": ["D:\\ai\\work", "D:\\notes", "C:\\Users\\temp\\Documents\\deepseek-harness\\default-workspace"],
  "allow_write": true,
  "allow_run": true,
  "run_timeout": 60,
  "max_output": 8000,
  "max_rounds": 8
}
```

关掉写或执行就把 `allow_write` / `allow_run` 置 false，界面上仍可对话，只是写和跑会被拒绝。

**接口**：`POST /api/agent/step`（带 21 个 tools 转发 Ollama）、`POST /api/agent/tool`（执行单个工具）、
`GET|POST /api/agent/config`（读配置）。三个都要带令牌，见下面的「网关鉴权」。

**网关鉴权（第 0 道关，2026-11-28 加；11-29 换成会话 + CSRF）**

上面四道关都在「动作」层面。问题是浏览器里任何一个页面——广告位、钓鱼站、被挂马的博客——都能跨域
POST 到 127.0.0.1:8765，而以前 `end_headers()` 无条件回 `Access-Control-Allow-Origin: *`、
`/api/agent/tool` 又不验身份。也就是说那些黑名单根本来不及生效：请求压根不经过模型，直接进网关。

现在网关自己先挡一遍，两条通道：

| 闸 | 判据 | 拦什么 |
|---|---|---|
| Host | 必须是 `127.0.0.1:8765` / `localhost:8765`（静态页也查） | DNS rebinding、raw socket 不带 Host |
| Origin / Sec-Fetch-Site | 带 Origin 就要同源；`cross-site` 直接拒 | 跨站 `fetch`、表单 POST、CORS 预检偷渡 |
| 浏览器通道 | HttpOnly 的 `mozha_sid` + `X-Mozha-CSRF` 请求头 | 别的网页替你调接口 |
| 命令行通道 | `X-Mozha-Token`，值在 `webgate.token` | 没有凭据的一切调用 |
| Content-Type / 限流 | POST 必须 JSON（否则 415）；按路径每分钟配额（超了 429） | `text/plain` 偷渡、本机脚本误循环 |

细节：

- 会话 ID 32 字节 URL-safe，放在 **HttpOnly** cookie 里，JS 读不到，外带不走。
- CSRF 值是 `HMAC(会话密钥, 会话 ID)`，放在可读的同名 cookie 里当载体，但**校验只认请求头**——签名双提交。
- 两道闸：闲置 12 小时失效，从建立算起最多 24 小时；内存里最多留 500 个会话。
- 页面加载时由网关下发两个 cookie 并注入引导脚本，**磁盘上的 index.html 不含任何令牌**。
- 重启网关会换会话密钥，浏览器里那张旧页面必然拿 403；引导脚本自动刷新一次，不用手动 Ctrl+R。
- 侧栏「退出」= `POST /api/logout {"all":true}`，吊销本机所有会话并清 cookie；对话记录在 localStorage，不动。
- 只有 `/api/health` 免会话（`launch-ui.ps1` 拿它探活，返回内容不含路径和密钥）。
- 跨源响应不再回 `*`，只对白名单 Origin 回显；同源请求本来就不需要 CORS 头。
- 响应带 CSP：`connect-src` 只放行 `'self'`（模型调用走 `/ollama/*` 代理，页面不再直连 11434），`img-src` 只放行 data/blob；外加
  `X-Frame-Options: DENY`、`frame-ancestors 'none'`、COOP、`Permissions-Policy`。

命令行调用要自己带头：

```powershell
$t = (Get-Content <root>\webgate.token -Raw).Trim()
$b = '{"name":"list_dir","args":{"path":"D:\\ai\\work"}}'
Invoke-RestMethod -Uri http://127.0.0.1:8765/api/agent/tool -Method Post `
  -Headers @{ "X-Mozha-Token" = $t } -ContentType "application/json" `
  -Body ([Text.Encoding]::UTF8.GetBytes($b))
```

这套是「浏览器边界」的补丁，不是完整认证：令牌文件在同机可读，本机进程本来就能做任何事；
它挡的是**网页里的 JS 替你执行命令**这条真实路径。会话层挡的是「别的网页」，不是「页面里的 XSS」——
CSRF cookie 必须可读，所以真出了 XSS，它照样能自己调接口；那时候靠的是 CSP 的 `connect-src`
把外带出口堵死，以及 `md()` 的转义。要更严，把"专"档去掉，或者给写/执行加上按次确认——
但那是体验的取舍，不是安全漏洞。

工具调用不必用 27B：实测 `granite4.2:8b` 6.1s、`qwen3.5-9b` 7.0s 就能正确给出 tool_calls，
`bonsai-2:27b` 要 11.6s。干活的活优先用 9B。


### 专用小模型（OCR 与向量）

两个都不参与对话，单独走 API。

**glm-ocr** —— 0.9B，文本+图像，128K 上下文，OmniDocBench V1.5 拿 94.62 分。

```powershell
$b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes("截图.png"))
$b = @{
  model   = "glm-ocr:q8_0"
  prompt  = "Text Recognition:"
  images  = @($b64)
  stream  = $false
  options = @{ temperature = 0; num_predict = 2048 }
} | ConvertTo-Json -Depth 6 -Compress
Invoke-RestMethod -Uri http://127.0.0.1:11434/api/generate -Method Post `
  -Body ([Text.Encoding]::UTF8.GetBytes($b)) -ContentType "application/json"
```

提示词前缀决定任务：`Text Recognition:` 逐字转写，`Table Recognition:` 表格转 markdown，`Figure Recognition:` 图表理解。

实测一张 1360×900 的界面截图，8.87 秒出 329 token（305 tok/s），整屏中文逐行抄准，连「23.4s · 107 字」这种小字都没错。

**embeddinggemma-2** —— 270M，768 维，可截到 512/256/128 维，文本和图片落在同一个向量空间。

```powershell
$b = @{ model = "embeddinggemma-2:270m"; input = "要向量化的文本" } | ConvertTo-Json -Compress
Invoke-RestMethod -Uri http://127.0.0.1:11434/api/embed -Method Post `
  -Body ([Text.Encoding]::UTF8.GetBytes($b)) -ContentType "application/json"
```

**三个模型同时驻留**要改 `OLLAMA_MAX_LOADED_MODELS`。默认 1，一次只能装一个；改成 3 后实测：

| 组合 | 总占用 | 剩余 |
|---|---|---|
| qwen3.5-9b(32K) + glm-ocr + embed | 8.38 GB | 1,463 MiB |
| gemma-4-12b(32K) + glm-ocr + embed | 11.5 GB | 449 MiB |

两组都 100% GPU，没有层被赶到 CPU。12b 那组只剩 449 MiB，系统或浏览器再抢显存就会开始 offload，跑长对话时留意。

12b 刚加载时会先把它俩卸掉腾显存，之后再拉回来，第一轮 OCR 会多 2 秒左右，不是故障。

**界面上已经接好两处**

- 图片缩略图左下角有个「文」按钮，点一下走 glm-ocr，识别结果直接填进输入框，可以改完再发。想让它读表格就在控制台调 `ocrImage(dataUrl, "table")`，前缀换成 `Table Recognition:`。
- 侧边栏多了一个「语义搜索对话…」输入框，用 embeddinggemma-2 按意思找会话，不靠关键词匹配。相似度门槛 0.22，实时算不落盘。
- 模型下拉框已经把 `embed*` 过滤掉了（embedding 不生成文本，对话直接 400）；`glm-ocr` 仍在下拉框里、排最后并标「（OCR）」，选它只能配图做识别，普通对话答不好。

调试用 `?apitest=1`，会在状态栏打一行验证结果（向量维度、余弦值、OCR 字数）。

### HTTP API

```powershell
$b = @{
  model = "qwen3.5-9b:latest"
  messages = @(@{ role = "user"; content = "问题" })
  stream = $false
  think = $false
  options = @{ temperature = 0.7; num_ctx = 32768; num_predict = 2048 }
} | ConvertTo-Json -Depth 8 -Compress

Invoke-RestMethod -Uri http://127.0.0.1:11434/api/chat -Method Post `
  -Body ([Text.Encoding]::UTF8.GetBytes($b)) -ContentType "application/json"
```

### 温度和思考深度

**温度**（顶栏滑块，0 到 3.0）

| 区间 | 标签 | 适合 |
|---|---|---|
| 0 – 0.3 | 严谨 | 写代码、提取字段、事实问答、JSON 输出 |
| 0.4 – 0.7 | 日常 | 普通对话、解释概念 |
| 0.8 – 1.2 | 创作 | 写文章、起名、头脑风暴 |
| 1.3 – 2.0 | 发散 | 想要意外的措辞 |
| 2.1 – 3.0 | 放飞 | 修辞失控，但事实与格式仍可靠 |

温度 3.0 实测不会崩：五道省会对全对，250 字产品介绍结构完整、功能与行动号召齐全。代价是话变多、修饰语堆叠、自带营销腔（「私密 AI 时代」「数字护卫」这类）。写文案是加分，写技术文档是灾难。

两个模型的官方推荐值都是 1.0，配 top_p 0.95。低于 0.3 会出现句子僵硬、反复用同一个词。

**思考深度**（顶栏下拉，关 / 低 / 中 / 高 / 满）

Ollama 的 `think` 参数虽然接受 `low` `medium` `high` `max` 四个字符串，但实测对思考量毫无影响：三个档位思考字数都是 2464 字。所以这里改成用 system prompt 注入来控制。

实测效果差很远：

| 模型 | 极简指令 | 深度指令 |
|---|---|---|
| gemma-4-12b | 思考量 -40% | 思考量 +73% |
| qwen3.5-9b | +2%（无效） | -13%（反向） |

gemma 明显受控，qwen 基本不受控，甚至加「深度」指令还变短。用 qwen 时这个档位约等于开和关的区别。输出配额随档位调整：关 2048、低或中 4096、高 6144、满 8192。

**采样策略**（「训示」面板里）

温度只决定在有资格的候选词里挑得多大胆，真正限制候选范围的是 top_k 和 top_p。

| 档位 | 参数 | 效果 |
|---|---|---|
| 稳定 | gemma top_k=64，qwen top_k=20，两者 top_p=0.95 | 候选集被锚住，温度 3.0 也不崩 |
| 无根 | top_k=0，top_p=1.0 | 候选池放大到整个词表，没有任何锚点 |

同一个问题、同样温度 3.0，两档的实测对比：

稳定档输出：「大海是一个巨大的、一直在呼吸的生命……海浪是一群永远不会疲倦的白马，从远方奔跑而来。」

无根档输出：「我要猴>>>> Concerned passions zu kiaoverview ভিট 노льше欅keyвар brakingくれ多鬣娜ualclaimingpolyfills ಮುಂದ ارتباطভূিয়ান……」

英俄印阿泰藏混在一起，完全失去意义。后续又跑了 6 次（分析类 3 次、创作类 3 次），全部散架，异常字符占比 22% 到 38%。

所以「高温会崩」有前提：候选集必须放开到无根状态。在官方推荐的采样参数下，温度 3.0 只是让修辞变夸张、话变多，事实与格式仍然守得住。

默认锁在稳定档。

---

## 五、已知的坑

**思考语言改不动。** 两个模型默认用英文思考。用 system prompt 要求「全程中文思考」无效，实测加了之后英文占比反而更高。界面上有「译」按钮，点一下事后翻译，4243 字思考翻成 923 字中文约 8.8 秒。

**必须显式关思考。** 不传 `think: false`，模型会把输出配额全用在思考上，正文一个字都没有。qwen 问一个中文短问题，实测吃掉 200 token 的配额。

**OpenAI 兼容接口不能用。** `/v1/chat/completions` 忽略 `think` 参数，思考关不掉，正文返回空。只走原生 `/api/chat`。

**长文本走 `-File`，别用管道。** PowerShell 5.1 把多行中文通过管道传给外部程序时会丢掉前面几行，实测 300 token 的日志只送到 108 token。

**keep_alive 当前是 30 秒。** 每次请求续期 30 秒，超时自动卸载。好处是打游戏不吃显存，代价是隔一会儿再用要等 3.5–5 秒重新加载，文件缓存被挤掉时要等 36 秒。想改在 `start-ollama.cmd` 里改 `OLLAMA_KEEP_ALIVE`。

**上下文上限按模型走（32K–128K，见第二节的上下文上限表）。** 超了直接报错 `request (42020 tokens) exceeds the available context size`，不会静默截断。界面上有进度条，70% 变黄 90% 变红，超过 85% 会提示用「压缩」。

**别用 nvfp4 版本。** Ollama 库里那些 `-nvfp4` 标签是 MLX 格式（给苹果的），Windows 默认包没有 MLX 运行时，下载阶段就会报错。而且即便跑起来，llama.cpp 里走的也是 int8 整数路径，实测比 q4_K_M 慢 26%。

**不要指望上 26B/27B（用 4-bit 的话）。** gemma4:26b 权重 15.8GB，12GB 卡要溢出 5GB；qwen3.5:27b 稠密模型溢出后掉到 10 t/s 左右。另外 Ollama 对 gemma 的滑窗层 KV 预算高估 7.3 倍（8K 上下文估 3.52GB，实际 0.48GB），30 层专家全被赶到 CPU，速度掉一半。Windows + 5070 Ti + 32GB 这个组合还有 50% 加载失败率的已知 bug。

例外是走 2-bit 量化：`bonsai-2:27b`（26.9B，Q2_0）只有 7.1 GiB，实测 100% 在 GPU 上跑，知识题四道全对。代价是速度慢一半——每 token 要过 8.4 GB 权重，带宽摆在那。

**lfm 系列强行思考，而且不分离。** `lfm2.5` 是 reasoning-only，传 `think:false` 时它照样思考，但 `<think>` 块会混进 `content` 字段（`thinking` 字段为空），还把 `num_predict` 配额吃光——问一句话它能想 3000 字，正文一个字不剩。必须传 `think:true` 才会正确分离到 `thinking`。墨匣里已对 lfm 强制 `think:true` 且把配额提到 6144，但它的「脱口」档等于失效。

**`ollama pull` 会卡死在大文件上。** 三次实测都停在同一个位置不再前进（774 MB、906 MB），registry 本身 HTTP 200 正常，是它自己的分片下载器停住了。partial 文件是预分配出来的，看到 906 MB 不代表下完了，只代表文件长度被 truncate 过，实际写了多少看不出来。

绕法：从 registry 拿 manifest，对每个 blob 的预签名地址做多路 Range 并发下载，拼回 `blobs/sha256-<hex>`，再把 manifest 原文写到 `manifests-v2/ollama.com/library/<模型>/<标签>`。脚本在 `.agent/tmp/fetch-blobs.ps1`。

实测速度：单连接 0.45 MB/s，8 并发 0.94 MB/s，24 并发 2.29 MB/s（分片密集时能到 4.3）。glm-ocr 的 1735 MB 用 24 并发跑了约 7 分钟。blob 地址是 307 跳转到 Cloudflare R2 的预签名 URL，24 小时有效，无需鉴权。

---

## 六、目录结构

```
<root>\
├─ ollama\              程序本体
├─ models\              模型文件（blobs / manifests）
├─ dl\                  下载原件，可删，省 7.9GB
├─ ui\
│  ├─ index.html        界面（单文件，无外部依赖）
│  ├─ icon.ico          桌面图标
│  ├─ icon.png          favicon
│  └─ make_icon.py      图标生成脚本
├─ start-ollama.cmd     启动服务
├─ launch-ui.ps1        启动界面（服务 + 窗口）
├─ webgate.py           8765 网关：静态页面 + /api/research（墨铎检索）
├─ stop-ui.cmd          全部停掉
├─ ollama.cmd           命令包装
├─ llm.ps1              单次调用
├─ agent.ps1            工具调用执行器
├─ ask.ps1              简版问答
├─ chat.ps1             终端对话
├─ bench.ps1            测速
├─ setup.ps1            安装自检
└─ Modelfile.*          模型构建定义
```

---

## 七、常用维护

```powershell
# 服务没反应
Get-Process ollama | Stop-Process -Force
<root>\start-ollama.cmd

# 网关令牌（命令行调 /api/* 时用）
Get-Content <root>\webgate.token -Raw

# 轮换令牌：删掉文件再重启网关，会自动生成新的
Remove-Item <root>\webgate.token

# 换端口（Host/Origin 白名单跟着端口走，不用改代码）
python <root>\webgate.py 8770

# 看服务日志
Get-Content <root>\serve.err.log -Tail 30

# 腾显存
<root>\ollama\ollama.exe stop qwen3.5-9b

# 删掉不用的模型（腾磁盘，也从下拉框移除）
<root>\ollama\ollama.exe rm lfm2.5:8b

# 清理下载缓存（省 7.9GB，不影响模型）
Remove-Item <root>\dl\* -Force

# 重新导入模型（模型文件删了或损坏时）
<root>\ollama\ollama.exe create qwen3.5-9b -f <root>\Modelfile.qwen3.5-9b
<root>\ollama\ollama.exe create gemma-4-12b -f <root>\Modelfile.gemma-4-12b
```

### `ollama pull` 卡死时怎么拉模型

官方 pull 在大文件上会停住不动（见第五节）。绕法是两个脚本：

```powershell
# 1) 先看 manifest、算体积、只下 config（几 KB，不碰权重）
python <root>\registry-probe.py <模型名> <标签>
#    例: python <root>\registry-probe.py inkling-2-mini 26b-a5b-iq4_NL

# 2) 分片并发下载（滑动窗口，32 路 × 4MiB）
powershell -NoProfile -ExecutionPolicy Bypass -File <root>\fetch-model.ps1 `
  -ManifestPath "<root>\models\manifests-v2\ollama.com\library\<模型名>\<标签>" `
  -ModelName "<模型名>" -ModelTag "<标签>" -Par 32 -ChunkMB 4
```

第 1 步会把 manifest 写到 `<root>\models\manifests-v2\ollama.com\library\<名字>\<标签>`，所以第 2 步的路径直接用第 1 步的结果。

实测速度：单连接 0.34–0.45 MB/s，32 路滑动窗口 **7–8.8 MB/s**。17 GiB 约 40 分钟，7.7 GiB 约 18 分钟。

注意：批处理版本（起 32 个 → 等全完 → 再起 32 个）会掉到 2.8 MB/s，因为每批末尾只剩几个进程在跑。必须用当前的滑动窗口版本。

模型若需重新下载，用 HF 镜像而不是 Ollama 官方源：

```
https://hf-mirror.com/unsloth/Qwen3.5-9B-GGUF/resolve/main/Qwen3.5-9B-Q4_K_M.gguf        5.29 GB
https://hf-mirror.com/unsloth/Qwen3.5-9B-GGUF/resolve/main/mmproj-F16.gguf               0.86 GB
https://hf-mirror.com/unsloth/gemma-4-12b-it-GGUF/resolve/main/gemma-4-12b-it-Q4_K_M.gguf  6.63 GB
https://hf-mirror.com/unsloth/gemma-4-12b-it-GGUF/resolve/main/mmproj-F16.gguf             0.16 GB
```

官方源当前实测单连接 0.45 MB/s，24 路并发 2.29–4.3 MB/s；镜像 8.86 MB/s 更快，但只覆盖有现成 GGUF 的模型。glm-ocr 这类新架构（GLM-V）镜像上没有转换好的文件，只能走 registry 分片下载。
