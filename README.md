# 🎬 Clio — AI 预处理流水线

> 🧠 **原片 → 压缩 → AI 理解 → 同日一致性 → 口播文案 → 剪辑规划 → 剪映成片**
>
> 专为旅行 vlogger 打造的 CLI + Web UI 工具，把你的 GoPro / 手机 4K 素材喂给 AI，自动生成摘要、时间轴、口播稿和剪辑顺序，最后在 **剪映 (CapCut)** 里加特效、对口型收尾。

[![CI](https://github.com/Leisurelybear/Clio/actions/workflows/test.yml/badge.svg)](https://github.com/Leisurelybear/Clio/actions/workflows/test.yml)
[![codecov](https://codecov.io/gh/Leisurelybear/Clio/branch/main/graph/badge.svg?token=PEG3XQM76C)](https://codecov.io/gh/Leisurelybear/Clio)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](README.en.md) · **简体中文**

---

## ✨ 特性一览

| | 特性 | AI 驱动 | 说明 |
|---|------|---------|------|
| 🗜️ | **智能压缩** | | 4K → 640p · 默认单声道 64 kbps 音频 · 短视频按目标体积估算码率，长片保底 800 kbps 以便分析（逻辑窗） |
| 🤖 | **AI 视频理解** | ✅ Gemini | 看懂画面 → 标题 / 地点 / 心情 / 摘要 / 时间轴 |
| ✍️ | **AI 口播文案** | ✅ DeepSeek | 基于模板 + AI 分析，自动写 vlog 旁白稿 |
| 📋 | **AI 剪辑规划** | ✅ DeepSeek | AI 编排片段顺序、目标时长、主题 |
| 🧠 | **AI 语音转录** | ✅ Whisper / 云端 ASR | faster-whisper 本地引擎 + 阿里云 Paraformer 云端引擎，一键切换 |
| 🔧 | **AI 审阅修正** | ✅ DeepSeek | trip 上下文审阅已有输出，支持定点修复 `--fix` |
| 🏷️ | **烧录序号** | | 把编号水印写到压缩视频上，剪映里对照不乱 |
| ✂️ | **精准裁剪** | | 按规划逐段裁剪，支持快剪 / 重编码 |
| 🌐 | **Web UI 编辑器** | | 零外部依赖，浏览器看视频 + 编辑 + 跑流水线 |
| 🗂️ | **任务中心与通知** | | 跨项目持久化后台任务、实时进度、失败重试和通知收件箱 |
| 🚀 | **一键全流程** | ✅ | `run --day day1` 跑完压缩→转录→分析→同日一致性→口播→规划→计划口播→标号；裁剪另跑 `cut` |

---

## 🖥️ Web UI 编辑器

**纯 Python 标准库**（`http.server`），无需 Node.js、无需 npm、无需构建。

<div align="center">
  <img src="docs/screenshots/pipeline.png" alt="四阶段流水线运行页" width="85%">
  <br><sub>🏃 四阶段运行：准备、理解、规划、交付</sub>
  <br><br>
  <img src="docs/screenshots/tasks.png" alt="跨项目任务中心" width="85%">
  <br><sub>🗂️ 跨项目任务中心与实时事件</sub>
  <br><br>
  <img src="docs/screenshots/plan.png" alt="规划编辑与就绪检查" width="85%">
  <br><sub>📋 规划编辑、预览与就绪检查</sub>
  <br><br>
  <img src="docs/screenshots/settings.png" alt="全局与项目配置" width="85%">
  <br><sub>⚙️ 全局 / 项目配置表单</sub>
  <br><br>
  <img src="docs/screenshots/logs.png" alt="会话日志与筛选" width="85%">
  <br><sub>📝 实时会话日志与历史筛选</sub>
</div>

- 🎥 **HTML5 播放器** — 拖动 / 跳转 / 倍速（0.5x~2x）/ Range 请求
- 📂 **源切换** — 一键切换「压缩版」/「原视频」视图
- ✂️ **成片优先预览** — 已裁剪时直接播放标准 `output/cuts/<day>` 片段，缺片自动回退源视频；规划页支持全局时间轴、波形和选区编辑
- 📝 **编辑工作区** — 分析 / 口播 / 规划，改完 Ctrl+S 保存
- ⚙ **图形化配置** — 所有 YAML 字段渲染为表单，全局 / 项目双模式
- ▶ **四阶段流水线执行** — 准备（压缩/转录）、理解（分析/同日一致性）、规划（口播/剪辑规划/计划段口播）、交付（标号）；支持单阶段下一步、重跑、覆盖确认、实时进度和 ETA
- 🧰 **ffmpeg 一键安装** — 缺少依赖时在弹窗内下载校验后的静态构建，支持进度、取消与失败回退
- 🔄 **本地 Whisper 模型下载** — UI 内一键下载，自动重跑转录；云端引擎无需下载模型
- 🗂️ **任务中心与通知** — 跨项目持久化任务历史、阶段进度、取消/重试；任务事件和 UI 警告进入可分页筛选的通知收件箱，可选桌面系统通知

启动：`python main.py serve` → 浏览器打开 `http://127.0.0.1:8765`

运行页把原来的多步骤列表收敛为四个可独立推进的阶段：

1. **准备**：压缩、可选转录；转录不可用时可明确跳过。
2. **理解**：Gemini 视频分析、同日实体与重复场景一致性。
3. **规划**：整片口播、分阶段剪辑规划、计划段口播；规划采用候选片段 → 大纲 → 选镜 → 审阅的校验链。
4. **交付**：烧录序号；裁剪和 JianYing 草稿导出按需单独执行。

规划保存前会运行就绪检查：错误会阻止裁剪/导出，警告可在确认后用 `--force` 继续。任务中心和通知中心独立于当前项目，页面切换后仍保留历史与实时事件。

安全提示：

- 默认只监听 `127.0.0.1`，只允许本机浏览器访问。
- 使用 `python main.py serve --host 0.0.0.0` 会暴露到局域网，其他设备可能访问项目目录、视频预览和配置接口；只在可信网络中使用。
- 暴露到局域网时建议显式设置 `--token <随机长字符串>`；未设置时服务会自动生成 API Token 并在终端打印 `Token URL`。
- 不要把 UI 直接暴露到公网；如需远程访问，优先使用 VPN / SSH 隧道。

---

## 🧩 流水线步骤

```mermaid
graph LR
    A[📹 4K 原片] --> B{🗜️ 压缩}
    B --> C[🧠 Whisper 转录]
    C --> D[🤖 Gemini 分析]
    D --> E[🧩 同日一致性]
    E --> F[✍️ DeepSeek 口播]
    E --> G[🤖 DeepSeek 规划]
    C --> G
    G --> H[🎙️ 计划段口播]
    G --> I[✂️ 裁剪片段]
    B --> J[🏷️ 烧录序号]
    H & I & J --> K[🎬 剪映成片]

    style C fill:#e1f5fe,stroke:#01579b
    style D fill:#f3e5f5,stroke:#7b1fa2
    style E fill:#e8eaf6,stroke:#3949ab
    style F fill:#fff3e0,stroke:#e65100
    style G fill:#e8f5e9,stroke:#1b5e20
```

| 步骤 | AI 引擎 | 命令 | 输入 → 输出 |
|------|---------|------|------------|
| 1️⃣ 压缩 | | `compress` | 4K 原片 → 640p 压缩文件；5 MB 是可调体积预算，视频码率限制在 800–8000 kbps 内，默认单声道 64 kbps 音频（1 原片 1 文件） |
| 2️⃣ 🧠 **AI 转录** | **Whisper** / 云端 ASR | `transcribe` | 压缩视频 → 语音字幕（本地或云端） |
| 3️⃣ 🤖 **AI 分析** | **Gemini** 2.5 Flash | `analyze` | 压缩视频 + 转录 → AI 摘要 + 时间轴 JSON |
| 4️⃣ 🧩 **同日一致性** | **DeepSeek** / OpenAI | `run --day day1` | 当天分析 JSON → 统一实体名 + 标记重复场景 |
| 5️⃣ ✍️ **AI 口播** | **DeepSeek** / OpenAI | `scripts` | 分析 JSON → AI 生成旁白文案 |
| 6️⃣ 🤖 **AI 规划** | **DeepSeek** / OpenAI | `plan --day day1` | 分析 + 转录 + 一致性报告 → AI 编排剪辑顺序 |
| 7️⃣ 🎙️ **计划段口播** | **DeepSeek** / OpenAI | `run --day day1` | 计划片段 + 转录 → 分段口播 |
| 8️⃣ 🔧 **AI 审阅** | **DeepSeek** / Gemini | `refine` | 已有输出 + trip 上下文 → AI 修正 |
| 9️⃣ 裁剪 | | `cut --day day1` | 规划完成后单独运行 → 按时间轴截取片段 |
| 🔟 标号 | | `label` | 压缩视频 → 烧录序号水印 |
| 🚀 流水线 | AI + 媒体 | `run --day day1` | 按四阶段执行准备、理解、规划和交付；支持从运行页选择下一阶段、覆盖已有产物；裁剪/导出按需另行运行 |

> 💡 支持**单个文件**处理：`python main.py analyze -i "output/compressed/001_GL010685.mp4"`
> 💡 每步独立运行、自动跳过已有输出，加 `--force` 强制重跑
> 💡 对比多个视频模型：`python main.py compare-models -i "output/compressed/001_GL010685.mp4" --models gemini:gemini-2.5-flash gemini:gemini-2.0-flash`

---

## 🚀 快速开始

### 📦 一行安装

```bash
# Windows 🪟
.\setup.ps1

# Linux / macOS 🐧
./setup.sh
```

脚本自动：创建虚拟环境 → 安装依赖 → 安装 ffmpeg → 创建 `.env`。Windows/Linux 的包管理器安装失败或当前进程未刷新 PATH 时，会继续下载经过 SHA256 校验的静态构建；macOS 使用 Homebrew，失败时给出手动安装说明。

> 💡 CLI、Web UI（`serve`）不需要 GUI 依赖。只有要用 `python main.py desktop` 打开原生窗口时，才需要安装桌面可选依赖：`python -m pip install '.[desktop]'`（会安装 pywebview）。`requirements-locked.txt` 是含桌面依赖的完整构建锁文件；只想跑 CLI 时用 `requirements.txt` 即可。

### 🔑 配置 API Key

```bash
# 编辑 .env 填入你的 Key
GEMINI_API_KEY=你的_Gemini_API_Key
DEEPSEEK_API_KEY=你的_DeepSeek_API_Key
```

### ⚙️ 修改配置

配置已拆分为两层：

- **`config.yaml`**（全局）：AI 厂商、默认任务绑定、代理、编解码参数等跨项目通用设置
- **`project.yaml`**（项目）：AI 上下文、任务覆盖、压缩尺寸、whisper 语言等项目级个性化

```bash
cp config.example.yaml config.yaml
# 全局配置：编辑 ai.providers、ai.default_tasks 等
# 项目配置：在项目目录放置 project.yaml（参考 docs/project.example.yaml）
```

### Credential management

Global Settings includes a Credentials panel for provider and Aliyun transcription keys.
Replace a single credential, reveal it for 30 seconds after confirmation, or explicitly migrate
legacy keys. Provider forms use the same credential service and never rewrite the full `.env` file.

Automatic resolution uses inherited process environment, OS keyring, `.env`, then legacy inline
configuration. The panel shows effective and shadowed sources. Saving a credential preserves shell
values; deleting a backend entry can expose a remaining source. Registered entries in the advanced
`.env` editor are owned by Credential Manager.

Desktop builds include the native keyring adapter. For a source or wheel installation, enable it
with `python -m pip install '.[keyring]'`. Headless installations can keep using `.env` without
keyring. Unavailable OS storage is reported; explicit migration falls back to `.env`. Migration
copies and verifies the value, adds global `credential_ref` metadata, and retains the old `.env`
entry until the user explicitly deletes that backend entry. `project.yaml` never owns credentials.

### 🌐 界面语言

界面支持**中文 / English**，三种切换方式（优先级从低到高）：

1. **Web UI**：点击顶栏的 `中` / `EN` 按钮一键切换（无需刷新），或在 设置 → 全局配置 → 「界面语言」中修改后保存
2. **配置文件**：`config.yaml` → `ui.language: zh-CN`（或 `en`）
3. **环境变量**：`CLIO_LANG=en python main.py check`（优先级最高，适合 CLI 与一次性运行）

CLI、doctor、Web UI 的用户可见文案全部跟随同一个语言设置。

### ▶️ 跑起来

```bash
# 🏃 全流程
python main.py run -p "E:/Videos/🇫🇷巴黎之旅" --day day1

# 🔍 只看环境
python main.py check

# 🌐 启动 UI
python main.py serve
```

---

## 🧠 AI 多厂家支持

| 任务 | 推荐厂家 | 类型 | 说明 |
|------|---------|------|------|
| 🎬 视频分析 | **Gemini** 2.5 Flash | 多模态 | 看视频画面，输出标题/地点/时间轴 |
| ✍️ 口播文案 | **DeepSeek** / OpenAI | 纯文本 | 基于模板生成旁白 |
| 📋 剪辑规划 | **DeepSeek** / OpenAI | 纯文本 | 编排片段顺序 |
| 🔧 AI 审阅 | 同上（可独立配置） | 纯文本 | 用 trip 上下文修正输出 |

全局默认任务绑定写在 `config.yaml` 的 `ai.default_tasks`，新项目无需重复选择 Provider/模型。单个项目可在 `project.yaml` 的 `ai.tasks` 中覆盖任意任务；未覆盖的任务自动继承全局默认值。`refine_text` 默认跟随当前项目生效的 `video_analyze` 绑定，也可显式覆盖。支持 **OpenAI 兼容接口**（通义千问 / Kimi 等）以及本地 **Ollama**（`type: ollama`，无需 API Key，默认 `http://localhost:11434/v1`）。Provider 可通过 `capabilities` 声明 `video` / `text` 能力；视频分析任务会自动过滤并校验必须使用支持 `video` 的 Provider。OpenAI 兼容厂家可设置 `timeout_sec`，用于慢速网关或本地模型。Gemini Provider 可通过 `video_upload_max_mb` 调整单文件上传上限（默认 200 MB，超过会提示先压缩）。

可选视觉转场复核：在项目配置中设置 `plan.visual_transition_review: true` 后，日常规划完成时会使用 `video_analyze` 的 Gemini 绑定，最多复核 12 个相邻转场。该功能默认关闭；开启时只额外增加一次接触表图片请求。复核失败或返回格式不合法时保留已验证的计划，不影响正常生成。

📌 **trip 上下文自动注入**：行程背景、避免误判提示（如 "不要把戴高乐机场 RER 误认为曼谷"）统一写在 `templates/trip_context.md`，每次 AI 调用前自动插入。—

多模型视频分析对比：

```bash
python main.py compare-models \
  -i "output/compressed/001_GL010685.mp4" \
  --models gemini:gemini-2.5-flash gemini:gemini-2.0-flash
```

输出写入 `output/model_compare/`，包含完整 JSON 和 Markdown 摘要表，方便比较标题、地点、摘要、时间轴数量和 highlight 数量。

## 🎯 典型工作流

```
📹 下班到家，把 GoPro SD 卡插上电脑

> python main.py run -p "E:/2025-10 巴黎" --day day1
>   ⚙️ 压缩原片（短视频按体积预算，长片保底分析码率）
>   ⚙️ 扫描 3 个逻辑分析窗（共 34min 素材；不生成物理切片）
> ── 🤖 AI 介入 ──────────────────────
>   ✅ Whisper 语音转录 → medium 模型离线完成
>   ✅ Gemini 分析画面 → 输出标题 / 时间轴 / 摘要
>   ✅ DeepSeek 同日一致性 → 统一实体名、标记重复场景
>   ✅ DeepSeek 写完整片口播稿 → 符合模板风格
>   ✅ DeepSeek 编排规划 → day1 共 11 片段 / ~3min
>   ✅ DeepSeek 生成计划段口播 → 对齐最终入选片段
>   ✅ 序号水印烧录完成

> python main.py cut --day day1
>   ✅ 按规划裁剪完成 → output/cuts/day1/

> python main.py serve
  → 浏览器打开，看 AI 产出、调文案、改顺序、预览

📱 打开剪映，导入 output/cuts/day1/，拖拽、加特效、收工！
```

---

### 云端 ASR 配置

默认使用本地 faster-whisper。如需切换到云端引擎（解决 CUDA 依赖 / 打包版不可用）：

1. 在[阿里云百炼平台](https://bailian.console.aliyun.com/)开通服务并创建 API Key
2. 在 `.env` 中添加 `DASHSCOPE_API_KEY=sk-...`
3. 在项目设置（Web UI 或 `project.yaml`）中选择 `whisper.engine: aliyun`

运行前的依赖检查会跟随当前 engine：`local` 才检查 faster-whisper/cuBLAS，云端引擎只检查对应 API Key。
运行面板、视频菜单和转录页也会跟随当前 engine 展示对应引导：云端引擎不会提示下载本地模型。

切换引擎后，已有转录文件会因 `engine` 不匹配自动重新转录，并在任务日志中提示切换原因。

新增其他云端 provider 只需要在 `clio/asr/` 下新建文件并使用 `@register_provider` 装饰器注册，UI 下拉框自动出现新选项。

---

## 📁 项目结构

```
vlog-video-analysis/
├── main.py                    # 🎯 CLI 入口
├── config.example.yaml        # 📋 配置模板
├── setup.ps1 / setup.sh       # 🚀 一键安装
├── serve.ps1 / serve.sh       # 🌐 一键启动 UI
├── templates/
│   ├── trip_context.md        # 🗺️ 行程背景（自动注入 AI）
│   └── vlog_template.md       # 📝 口播模板（可自定义）
├── clio/
│   ├── compress.py            # 🗜️ ffmpeg 压缩
│   ├── analyze.py             # 🤖 AI 分析逻辑
│   ├── transcribe.py          # 🎙️ Whisper 转录
│   ├── prompts.py             # 💬 所有提示词模板
│   ├── pipeline.py            # 🔄 流水线编排
│   ├── config/                # ⚙️ 配置解析 / 校验
│   ├── asr/                   # 🎙️ ASR provider 注册表（local / aliyun / 可扩展）
│   ├── ai/                    # 🧠 AI 适配层（Gemini / OpenAI 兼容）
│   ├── tasks/                 # 📂 各步骤具体实现
│   ├── ui/                    # 🌐 Web UI（零依赖纯 stdlib）
│   └── tests/                 # 🧪 后端与 Web API 测试
└── output/
    ├── compressed/            # 🗜️ 压缩后的视频
    ├── texts/                 # 📝 AI 分析结果 JSON
    ├── transcripts/           # 🎙️ 语音转录 JSON
    ├── scripts/               # ✍️ 口播文案
    ├── plans/                 # 📋 剪辑规划
    ├── cuts/                  # ✂️ 裁剪片段
    └── labeled/               # 🏷️ 带有编号水印的视频
```

---

## 🧪 测试 & 质量

```bash
# 跑全部测试
python -m pytest clio/tests/ -v

# 前端类型检查与单测需要 Node.js 22.12+（Web UI 运行本身仍然无需 Node）
npm run typecheck
npm test

# 测试数量以 GitHub Actions CI 的 Python 3.11 / 3.12 平台矩阵为准
# GitHub Actions CI（Ubuntu + Windows + macOS · Python 3.11 / 3.12；Node 22.12+）
# 代码风格: ruff (format + lint)
```

主要覆盖范围：

- ⚙️ 配置加载、合并、校验与升级
- 🤖 Gemini / OpenAI 兼容 / Ollama Provider、重试、缓存与结构化输出
- 📂 压缩、转录、分析、同日一致性、规划、裁剪与导出编排
- 🌐 Web 路由、路径安全、任务中心、SSE 与错误响应
- 🖥️ 前端保存/冲突流程、计划历史、播放器预览与 i18n

> 本地可运行全量 pytest 与 Vitest；具体测试数量以 GitHub Actions CI 的 Python 3.11 / 3.12 平台矩阵和 Node 22.12+ 结果为准。

---

## 📚 文档

| 文档 | 说明 |
|------|------|
| [AGENTS.md](AGENTS.md) | 🧑‍💻 AI 接手维护手册（项目结构 / 约定 / 踩坑记录） |
| [ROADMAP.md](ROADMAP.md) | 🗺️ 需求追踪 & 路线图 |
| [docs/cli-reference.md](docs/cli-reference.md) | 📖 完整 CLI 命令参考 |
| [clio/ui/README.md](clio/ui/README.md) | 🖥️ Web UI 详细说明 |

---

---

## ❓ 常见问题

### 找不到 ffmpeg

1. 在 UI 的 ffmpeg 警告中点击「如何安装」→「自动安装」，可查看进度并取消
2. 运行 `setup.ps1`（Windows）或 `setup.sh`（Linux/macOS）自动安装
3. macOS 或不受支持的架构请按弹窗中的 Homebrew / 手动步骤安装，或在 `config.yaml` 填写 `paths.ffmpeg` / `paths.ffprobe`

自动安装只写入 `~/.local/share/clio/ffmpeg`（Windows 为 `%LOCALAPPDATA%\clio\ffmpeg`），不会覆盖显式配置路径。可用 `CLIO_FFMPEG_DIR` 修改管理目录。

### socksio package is not installed

```bash
python -m pip install -r requirements.txt
```

### File is not in an ACTIVE state

视频上传后需等待 Google 处理。工具已内置轮询；若仍失败，稍后重试。

### ConnectTimeout / 网络错误

确认代理可用，检查 `config.yaml` 中 `proxy.url`。

### pip 安装失败

务必使用项目虚拟环境（Windows: `.venv\Scripts\activate`，Linux/Mac: `source .venv/bin/activate`）：

```bash
python -m pip install -r requirements.txt
```

### 重新分析某个视频

删除 `output/texts/` 中对应的 `.txt` 和 `.json`，或设置 `analyze.skip_existing: false`。

---

## 🤝 贡献

个人 vlogger 效率工具，欢迎 [Issue](https://github.com/Leisurelybear/Clio/issues) 反馈和 PR。

```bash
# 本地开发
.\.venv\Scripts\activate   # Windows
source .venv/bin/activate   # Linux/Mac
ruff format .               # 格式化
ruff check .                # 检查
python -m pytest -v         # 测试
```

---

## 🚀 未来愿景

> 这只是开始。以下是我们正在探索的方向：

| 愿景 | 描述 |
|------|------|
| 🧠 **本地 AI 推理** | 接入 llama.cpp / ollama，纯本地运行，隐私无忧、零 API 费用 |
| 🖼️ **AI 封面生成** | 从视频中自动选帧 + 叠加标题，生成 YouTube / Bilibili 封面 |
| 🌍 **多语言口播** | AI 自动将中文口播翻译为英 / 日 / 法等多语言版本 |
| 🎵 **AI 配乐推荐** | 分析视频情绪 → 推荐匹配的背景音乐 + 自动卡点 |
| 🤝 **多人协作** | 项目共享、云端同步，团队 vlog 协作编辑 |
| 📊 **AI 剪辑评分** | 自动评估剪辑节奏、镜头多样性，给出改进建议 |
| 🏪 **插件市场** | 第三方插件系统：自定义 AI 步骤、导出模板、特效预设 |

**你的想法也欢迎 → [提 Issue](https://github.com/Leisurelybear/Clio/issues) ✨**

---

<p align="center">
  <b>🗜️ → 🤖 → ✍️ → 🧠 → 📋 → 🔧 → ✂️ → 🎬</b>
  <br>
  <sub>用 AI 加速你的 vlog 创作 · 从素材到成片，快人一步</sub>
</p>
