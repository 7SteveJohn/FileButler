<p align="right"><a href="README.md">English</a> · <b>简体中文</b></p>

<div align="center">
  <img src="icon/picture.png" width="130" alt="FileButler">
  <h1>FileButler · 本地智能文件管家</h1>
  <p><b>把杂乱的硬盘，变成能搜索、能提问的私人资料库。</b></p>
  <p>
    <a href="https://github.com/7SteveJohn/FileButler/releases/latest"><img src="https://img.shields.io/github/v/release/7SteveJohn/FileButler?color=4f8cff&label=release" alt="release"></a>
    <a href="https://github.com/7SteveJohn/FileButler/actions/workflows/ci.yml"><img src="https://github.com/7SteveJohn/FileButler/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2ea44f" alt="license"></a>
    <img src="https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6?logo=windows&logoColor=white" alt="platform">
    <img src="https://img.shields.io/badge/data-local%20first-2ea44f" alt="local first">
    <img src="https://img.shields.io/badge/LLM-Ollama%20%2F%20OpenAI%20compatible-4f8cff" alt="llm backends">
  </p>
  <p>
    <a href="https://github.com/7SteveJohn/FileButler/releases/latest"><b>↓ 下载安装包</b></a>
    &nbsp;·&nbsp; <a href="#它到底能做什么">能做什么</a>
    &nbsp;·&nbsp; <a href="#常见问题">常见问题</a>
    &nbsp;·&nbsp; <a href="#技术实现">技术实现</a>
    &nbsp;·&nbsp; <a href="#致谢">致谢</a>
  </p>
</div>

---

FileButler 是一个**完全跑在你自己电脑上**的文件管家：替你记住硬盘里有什么、让你用大白话找到文件、把文档变成能问答的知识库，并且在**动你文件之前先给你看一遍**。

AI 默认跑在你本机的 [Ollama](https://ollama.com) 开源模型上——数据不出机器、零成本；想换就换，LM Studio 或任意 OpenAI 兼容的云端 API 都支持，模型和后端由你自己挑。
不管有没有模型在跑，搜索、预览、整理、去重这些**都不依赖 AI**，照常能用。

**文件索引、全文 / 语义检索、OCR 全部本地运行，默认不依赖任何云 API。**不配置云端 API 时，主动联网只有三件事，全部由你点击触发：「检查更新」向 `api.github.com` 发 GET（无后台轮询）、下载新版安装包、下载可选的本地精排模型；文件数据从不上传。接入云端 API 后有三个上传点，都摆在你眼前：**提问**时把问题连同检索到的文档片段、最近几轮对话一起发给指定服务商；若「向量来源」也选了云端（默认跟随本地），**知识库索引**会把文档切块正文发给它做向量化——介意的话保持向量走本地即可，检索链路其他环节仍全在本机。

| 你现在的麻烦 | FileButler 的做法 |
|---|---|
| 找一份三个月前的 PDF，只记得大概写了什么 | 文件名、正文、图片文字一起搜；也可以直接问「那份报价单里写了什么」 |
| 想让 AI 读自己的文档，但不想上传到别人服务器 | 文档在本机解析、切块、向量化，默认由本地模型作答，数据不离开电脑 |
| 文件夹乱得不敢动，怕一整理就找不到 | 先出整理方案 → 逐条预览勾选 → 执行 → 不满意一键撤销 |
| 重复文件删完才后悔 | **不删除**，移进「待清理」文件夹，随时还原 |
| 装个 AI 又要账号又要充值 | 默认用本机开源模型，零成本；想接 LM Studio 或云端 API 也随你 |

## v2.0.0 重大更新

- **全新原生架构**：桌面壳层与核心引擎全面升级为 **Tauri v2 + Rust**，文件编目、内存索引、自然语言解析、向量检索、文件操作与任务调度全部原生运行；AI 与文档解析拆分为按需启动、空闲自动回收的独立瘦身子进程。
- **四库隔离存储与无损自动升级**：单库拆分为 `user.db` / `catalog.db` / `content.db` / `knowledge.db` 四库独立管理，消除写锁竞争并降低磁盘占用；首次启动自动检测 1.x 旧库，后台流式无损迁移并保留原有配置与模型。
- **可选 NTFS 极速索引服务**：安装向导与首次引导新增「详细索引库」与「NTFS 快速索引」选择，设置页支持一键 UAC 启停只读系统服务 `FileButlerUsnSvc`。
- **大白话自然语言搜文件**：零模型本地毫秒级解析时间、大小、格式与口语词，同步下推文件名、正文、知识库与画面语义多路检索；搜索框下方实时展示可删减的条件胶囊，并支持可选 AI 深度理解。
- **本地多模态与知识库升级**：支持 Ollama 自动探测与拉起、LM Studio 与 OpenAI 兼容云端 API 混搭接入；新增内置轻量搜图（Chinese-CLIP ONNX）、统一 ONNX 模型目录管理与一键无损搬迁、自动过滤系统/隐藏噪音条目。
- **界面全面焕新**：概览页重构为桌面级 Bento 布局与多段彩色存储条；三套重构主题（晨纸白 / 云雾灰 / 曜石黑）；去术语化 5 分区设置与任务中心抽屉；4 场景文件整理流程；全局文案精简及更协调的 Windows 原生字体混排。

## 30 秒上手

1. 到 [Releases](https://github.com/7SteveJohn/FileButler/releases/latest) 下载 `FileButler-Setup-2.0.0.exe`（约 62.8 MB），双击安装——**不需要管理员权限**，装在当前用户目录下（安装向导可按需选盘、选择「详细索引」或「NTFS 快速索引」及可选安装 `FileButlerUsnSvc` 极速索引服务）
2. 首次启动自动扫描桌面 / 文档 / 下载 / 图片 / 视频 / 音乐，几秒后就能搜到东西
3. 想要「问答」和「按意思搜」：装 [Ollama](https://ollama.com)，设置页按显卡推荐一键下载模型（`qwen3` 系列 + 向量模型 `bge-m3`）
4. 已经有 LM Studio 或云端 API？设置页「模型接入方式」直接切，不必装 Ollama

> **系统要求**：Windows 10 / 11 64 位。搜索、预览、整理、去重全部本地完成，不依赖任何外部服务。
>
> **安装说明**：安装包未做代码签名，Windows SmartScreen 可能提示「未知发布者」——点「更多信息」→「仍要运行」即可。

## 哪些要配置才能用

| 能力 | 前提 |
|---|---|
| 搜索、大白话自然语言筛选、预览、批量操作、重复检测、整理与撤销、清理、空间分析、周报、备份、配置导入导出 | 装完即用，不需要任何模型 |
| 问答、向量语义检索、AI 深度拆解、AI 分类、AI 重命名、文件摘要 | 需要一个对话模型：本机 Ollama / LM Studio / 任意 OpenAI 兼容 API |
| 按意思搜图、图片里的文字搜索 | 需在设置页开启；支持内置轻量搜图（Chinese-CLIP ONNX）、视觉模型或 Windows 内置 OCR |
| 自动知识库索引、全局热键、开机自启、检索精排 | 默认关闭，需在设置页开启 |
| iPhone 的 HEIC 照片 | 装完即可：缩略图、大图预览、拍摄时间、相似图检测都支持 |
| 旧版 `.doc` | 不支持解析与预览，请在 Word 中另存为 `.docx` |

## 它到底能做什么

### 🔍 找文件：比「只看文件名」多懂一点

- **自动文件编目（只读）**：启动自动扫描桌面 / 文档 / 下载 / 图片 / 视频 / 音乐等用户目录，后台实时监控增删改，新文件几秒内可搜
- **搜索语法**：`ext:pdf`、`size:>100mb`、`dm:本周`、`path:Desktop`、`path:"D:\项目 资料"`、`cat:图片`，可与关键词混用；`path:` 按磁盘上的真实路径匹配（含空格的路径加双引号即可；Windows 的用户目录实际叫 Desktop，不认中文别名，与 `dm:`/`cat:` 支持中文取值不同）；长词走 FTS5 全文索引，支持全拼 / 拼音首字母搜中文名（`baogao`、`bg` → 报告），可按相关度排序。日期关键词接受英文（`today` / `week` / `month` / `year`）或中文（`本周` / `本月`）；`cat:` 的取值固定用后端的中文分类名（`图片`、`文档`……），两种界面语言通用——列表里的分类标签只是翻译显示
- **照片认拍摄时间**：时间筛选优先按 EXIF 拍摄时间（拷贝、整理文件不会打乱照片的时间线），没有拍摄时间的文件退回修改时间；iPhone 的 HEIC 同样支持缩略图、预览、拍摄时间与相似图检测
- **自然语言搜索（零模型 + 可选向量/AI）**：直接输入「上周那个带预算表的 PDF 项目方案」「昨天拍的发票」「大于100M视频」，本地毫秒级解析时间/大小/格式/口语词并同步下推文件名、正文、知识库与画面语义多路检索；搜索框下方实时展示可微调的条件胶囊，复杂长句还可选用「AI 深度理解」拆解
- **图片语义搜索 + OCR**：支持内置轻量搜图（Chinese-CLIP ONNX，特征去偏且自动跳过小图噪点），也可配合视觉模型（qwen2.5vl）生成描述并转录图中文字；没有视觉模型时自动降级到 Windows 内置 OCR（默认关闭，需在设置页开启）；内置 ONNX 模型默认跟随 Ollama 模型目录，支持自定义目录与一键无损搬迁
- **内置预览**：文本 / 代码直接看，Markdown 渲染，Office 文档（`docx`/`xlsx`/`pptx`）与压缩包（`zip`/`tar.*`）免解压目录预览，PDF 窗口内打开，图片（含 HEIC/TIFF）大图预览，音视频内置播放与拖动；`Ctrl+F` 聚焦搜索，双击打开文件；从内容搜索或问答引用点进去会**直接定位到 PDF 的命中页、文本里高亮命中词**
- **筛完不用重来**：当前筛选条件可一键保存，下次点开即用；常看的文件加星收藏、打标签、写备注
- **批量操作**：多选后移动到 / 复制到 / 重命名（序列编号、`{date}_{parent}_{seq:03}` 模板命名、查找替换、AI 建议）/ 删除（进回收站）、复制路径
- **两个顺手工具**：对图片「OCR 取字」直接抄文字；对任意文件「哈希校验」算 SHA-256
- **中英双语界面**：设置 → 外观 可切换简体中文 / English，选择会记住（跟着应用走，不依赖浏览器语言）

### 💬 问文档：把资料变成会回答的知识库

- **自动知识库**：默认关闭，打开开关后监控目录里的新文档会自动解析、切块、向量化入库，不用手动建索引即可内容搜索与问答（关着时仍可手动「索引」建库）；支持 PDF / Office（旧版 `.doc` 除外，请另存为 `.docx`）/ 邮件 eml / 网页 HTML / 文本 / 代码等格式
- **问答 + 检索**：知识库页既能只搜原文片段（仅搜索），也能让本地模型基于原文作答；检索是「向量 + 关键词」双路融合（没装模型也能按关键词命中并引用原文），多轮追问自动改写检索词，回答附带来源（文件 · 章节 · 页码/工作表）并高亮正文实际引用的条目，点击引用直接在窗口内预览并翻到对应 PDF 页；可把范围限定在某个库文件夹或单个文件，只在这份资料里问
- **检索精排（可选）**：设置页可按需下载本地 rerank 模型（bge-reranker-v2-m3，CPU 推理）对检索结果读原文重排，进一步压准排序；默认关闭，任何不可用情况自动回退纯融合排序
- **任意目录建库**：手动添加文件夹即可纳入知识库
- **问答历史**：对话自动保存，左侧栏回看 / 继续 / 删除历史会话

### 🗂️ 整理与清理：动手前先给你看一遍

- **智能文件整理（4 大清晰场景）**：规则 + 本地大模型批量分类（扫描表支持逐行手动微调目标分类）→ 生成整理计划 → 逐条预览勾选 → 执行移动 → **全程可撤销**（也能重做）；整理方案可存为模板
- **重复文件 / 相似图片清理 + 待清理区管理**：三级哈希找精确重复，64 位感知哈希（`dHash`）找缩放 / 重压缩 / 连拍相似图 → 按规则或**组内并排对比预览**指定保留项 → 其余移入「待清理」隔离区（不删除，可撤销）；在**「待清理区」**标签页可随时查看各批次占用空间，确认无误后一键送入系统回收站彻底腾出磁盘
- **顺带三个体检**：查找大文件、检测同步/编号冲突副本、清理空文件夹
- **绝不静默移动**：每一步操作写入日志（时间 / 原路径 / 新路径），可按批次一键撤销

### 🖥️ 用起来顺手

- **概览页**：本地文件库规模、本周文件动态、空间占用（按类别 + 占用 TOP 目录）一屏看清
- **每周文件报告**：本周新增 / 体积 / 类别分布 / 大文件排行，可导出
- **模型管理**：自动探测内存与显存推荐合适模型，已安装模型与占用空间一目了然，一键下载 / 删除（删除前确认）
- **托盘常驻 + 全局热键**：关窗最小化到托盘；全局热键可选开启（默认组合 `Alt+Space`，设置页可改）；开机自启可选
- **深色模式**：跟随系统或手动切换
- **低打扰后台索引**：提供低占用 / 均衡 / 极速三档性能策略（小批量错峰脉冲、图片入模自动缩放至 ≤1024px、短驻留用完即卸、支持「仅电脑空闲时运行」及图片描述随时停止）
- **防爆 C 盘与存储瘦身**：首次启动自动推荐空闲非系统盘；数据盘 10 GB 预警 / 3 GB 自动熔断暂停后台索引与备份；向量支持 `float16` 半精度落盘（内存仍保持 `float32` 极速检索）、数据库自动备份采用 `.db.gz` 压缩归档、缩略图缓存支持上限配置与 LRU 淘汰
- **5 分区直白设置与任务中心抽屉**：按常规、AI 模型、智能搜索、存储与备份、高级 5 个分区组织，低频后台任务收纳至任务中心抽屉；内置更新支持静默升级后自动拉起新版，以及自动/国内镜像下载源兜底（全程 SHA-256 校验）
- **数据目录可迁移**：设置页一键搬迁数据库与缓存到任意位置（指针文件方案，含完整性校验）
- **数据库备份**：退出时每日自动备份保留 5 份，设置页可手动备份 / 恢复 / 压缩
- **配置导入导出**：换机器搬设置不用重新配
- **检查更新**：从 GitHub Releases 拉取新版本提示
- **监控目录与排除规则**：添加监控目录、排除目录、自定义规则，都在设置页搞定

### 🔒 隐私

- 数据全部存本机四库隔离 SQLite（`user.db` / `catalog.db` / `content.db` / `knowledge.db`）；默认不联网
- 可选的 `FileButlerUsnSvc` 为严格只读 NTFS MFT/USN 索引服务，不写入磁盘业务文件
- 云端 API **可选**：只有你主动填了，才会把提问文本发给你指定的服务商；密钥经 Windows DPAPI 本机加密保存，界面打码不回显，保存前可「测试连接」验证
- 可以「对话走云端、向量化留本地」——省钱混搭，两者独立配置

## 界面一览

| 页面 | 干什么 |
|---|---|
| **概览** | 桌面级 Bento 布局、多段彩色存储条、本周动态、模型接入与空间状态直达 |
| **文件** | 大白话自然语言搜文件、条件胶囊、三视图（列表/网格/时间线）、预览、收藏标签与批量操作 |
| **文件整理** | 4 大清晰场景：文件夹归类、空间瘦身（重复与相似图）、杂项清理（冲突副本/空文件夹）、撤销与恢复 |
| **知识库** | 问答研读、知识源管理、仅搜索、历史会话、引用溯源与识海记忆 |
| **设置** | 5 个直白分区（通用与外观、AI 模型、智能搜索、存储与备份、扫描与规则）+ 任务中心抽屉 |

<table>
  <tr>
    <td><img src="docs/screenshots/01-dashboard.png" width="420" alt="概览（Bento 布局与彩色存储条）"></td>
    <td><img src="docs/screenshots/02-files.png" width="420" alt="文件列表与筛选工具栏"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/03-organizer.png" width="420" alt="文件整理（4 大场景）"></td>
    <td><img src="docs/screenshots/05-knowledge.png" width="420" alt="知识库与问答研读"></td>
  </tr>
</table>

<p align="center"><img src="docs/screenshots/04-settings.png" width="760" alt="设置（5 分区与主题切换）"></p>

## 常见问题

**必须装 Ollama 吗？**
不必须。搜索语法、大白话自然语言筛选、预览、重复检测、规则整理、Windows 内置 OCR 与可选内置轻量搜图都不依赖对话模型；只有「问答、向量语义检索、AI 分类与可选 AI 深度拆解」需要。

**会把我的文件传上网吗？**
默认不会——走本机模型时数据不离开电脑。只有你自己在设置里填了云端 API 地址，才会把**你问的那段文字**发给你指定的服务商；文件本身始终不上传。

**整理文件会不会把文件弄丢？**
不会静默移动。所有移动先出计划给你逐条勾选；执行后写日志，可按批次撤销；目标重名自动改 `(1)`、`(2)`，绝不覆盖；重复文件只移进「待清理」，不删除。

**8GB 显存的显卡能跑吗？**
能。设置页会按显存自动推荐，8GB 档对应 `qwen3:8b`（约 6 GB）。

**支持 Mac / Linux 吗？**
目前只打包 Windows 10 / 11 64 位。

**怎么提需求、报 bug？**
直接开 [Issue](https://github.com/7SteveJohn/FileButler/issues) 说就行。

## 模型建议

设置页会自动探测本机内存与显卡（显存），推荐最合适的 Qwen3 模型并给出下载入口：

| 配置 | 推荐模型 | 大小 |
|---|---|---|
| 24GB+ 显存（RTX 3090/4090 等） | qwen3:32b | ~22 GB |
| 12~16GB 显存（RTX 4070/4060Ti 等） | qwen3:14b | ~10 GB |
| 8GB 显存 / 16GB+ 内存（无独显） | qwen3:8b | ~6 GB |
| 8~16GB 内存（低配/纯 CPU） | qwen3:4b | ~3 GB |

向量模型固定用 `bge-m3`（必装，~1.2 GB）。图片语义搜索需另装视觉模型 `qwen2.5vl:7b`（~6 GB，可选）。

命令行手动拉取：`ollama pull qwen3:8b` / `ollama pull bge-m3`

## 模型接入方式

**本地 Ollama（默认，免费）**：设置页自动检测。对话与向量模型默认「常驻 30 分钟」，
不会因空闲 5 分钟被卸载而每次重新载入（大模型载入要几十秒）；内存充裕可开
「启动时预载 + 常驻不卸载」，首次问答零等待。

**LM Studio（本机，免费）**：启动 LM Studio 的本地服务后，在「设置 → 模型接入方式」
切到「云端 API（OpenAI 兼容）」，点「检测本机服务」即可一键填入（默认
`http://127.0.0.1:1234/v1`，无需密钥），「拉取模型列表」直接选模型；向量化也走
LM Studio 的 embedding 模型，全程不装 Ollama。

**云端 API（OpenAI 兼容，可选）**：

- 内置常用服务商快捷填入：DeepSeek、智谱 GLM、Kimi、通义千问、硅基流动、OpenRouter、OpenAI、小米 MiMo，也支持任何 OpenAI 兼容端点（vLLM / LM Studio 等）
- 省钱混搭：对话走云端（质量好），向量化留在本地 `bge-m3`（完全免费）——两者可独立配置
- 密钥经 Windows DPAPI 本机加密保存在 `user.db`，除所填服务商外不经过任何第三方；界面上不回显
- 保存前可「测试连接」验证密钥与模型名

## 技术实现

<details>
<summary>点开看架构、技术栈与目录结构</summary>

桌面壳与核心引擎为 **Tauri v2 + Rust**，界面 Vue 3 + Naive UI（Vite 单文件内嵌），AI 与文档解析拆分为按需懒启动、空闲自动回收的瘦身 Python 子进程（`fb-ai-worker`，Windows Named Pipe JSON-RPC 2.0 通信）。
存储拆分为四库隔离单写者 SQLite：`user.db`（配置与状态）、`catalog.db`（文件编目 + 常驻内存索引快照）、`content.db`（正文 FTS5）、`knowledge.db`（知识库与向量），向量检索引擎基于 USearch，检索为向量 + FTS 混合融合（RRF）。
可选的 `FileButlerUsnSvc` 提供严格只读 NTFS MFT / USN Journal 极速索引；打包走 `scripts/build_v2_portable.py` + Inno Setup 安装包。

```
src-tauri/
  app/                Tauri v2 原生桌面壳、托盘、热键、DWM 与命令路由
  crates/
    fb-storage/       四库隔离存储与单写者仓储
    fb-catalog/       文件编目、监控与常驻内存索引快照
    fb-nlquery/       零模型大白话自然语言解析器
    fb-vector/        USearch 向量检索与去偏过滤
    fb-fsops/         原生文件操作、整理执行/撤销与去重
    fb-scheduler/     低打扰后台任务调度器
    fb-sidecar/       Named Pipe Sidecar 生命周期管理
    fb-usn-svc/       可选只读 NTFS MFT/USN 极速索引服务
worker/               按需启动的瘦身 AI 与文档解析子进程
backend/              共享解析、知识库、模型适配与 RAG 逻辑
frontend/             Vue 3 + Naive UI（Vite 单文件内嵌）
contracts/            四库 Schema 与 RPC 契约
tests/                Python 与契约自动化测试
```

**三条值得知道的设计约束：**

- **不静默动文件。** 一切文件系统改动都走「计划 → 预览确认 → 执行」模型，全程留日志、按批次可撤销；重复文件移进待清理区而不是删除，重命名冲突绝不覆盖。
- **AI 只是增强层。** 每个核心能力都有非 AI 路径：检索有 FTS5 关键词兜底而不是只靠向量，分类有规则引擎而不是只靠模型，OCR 有 Windows 内置引擎而不是只靠视觉模型。
- **后端中立。** 对话与向量模型独立配置，纯本地、纯云端、混合接入走同一条检索管线。

</details>

## 开发与打包

`docs/internal/` 下是开发交接笔记（HANDOFF / ROADMAP / UPGRADE_PLAN），写给接手维护的人和想深入实现的贡献者；不入仓库发布，也不影响软件使用。

<details>
<summary>点开看</summary>

### 开发模式

```bash
# 后端（Python 3.10+）
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt

# 前端（Node 18+）
cd frontend && npm install

# 终端 1：Vite 开发服务器
cd frontend && npm run dev

# 终端 2：桌面窗口（连接开发服务器，支持热更新）
.venv\Scripts\python main.py --dev
```

### 重新打包

```bash
.venv\Scripts\python scripts\build_v2_portable.py
"%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" FileButler.iss
```

### 测试

```bash
.venv\Scripts\python tests\run_all.py           # 统一测试入口（自动沙盒隔离跑全部离线套件）
cd src-tauri && cargo clippy --workspace --all-targets -- -D warnings
cd src-tauri && cargo test --workspace          # Rust 9 个 crate 单元测试与契约回归
.venv\Scripts\python tests\test_ai_classify.py  # AI 分类实测（需 Ollama）
.venv\Scripts\python tests\test_rag.py          # 知识库端到端（需 Ollama + bge-m3）
```

</details>

## 致谢

FileButler 站在这些开源项目的肩膀上，特别感谢小米开源的 **[Xiaomi-OCR-0](https://github.com/xiaomi-research/Xiaomi-OCR-0)**——0.8B 的文档解析模型，本应用扫描件 OCR 能力的核心。

同时感谢 [Tauri](https://tauri.app/)、[USearch](https://github.com/unum-cloud/usearch)、[Qwen3](https://github.com/QwenLM/Qwen3)（对话模型）、[bge-m3](https://huggingface.co/BAAI/bge-m3)（向量检索）、[Chinese-CLIP](https://github.com/OFA-Sys/Chinese-CLIP)（轻量本地搜图）、[PyMuPDF](https://pymupdf.readthedocs.io/)、[pypinyin](https://github.com/mozillazg/python-pinyin) 与 [Naive UI](https://www.naiveui.com/)。

## 许可证

MIT —— 见 [LICENSE](LICENSE)。
