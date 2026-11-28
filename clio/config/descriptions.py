"""Chinese descriptions for every config field. Used by UI to show tooltips."""

CONFIG_DESCRIPTIONS: dict[str, str] = {
    # paths
    "paths.project_dir": "项目目录，包含 videos.json 和 project.yaml 等配置",
    "paths.output_dir": "所有输出文件（压缩、转录、文案等）的根目录",
    "paths.ffmpeg": "ffmpeg 可执行文件路径，留空则自动搜索",
    "paths.ffprobe": "ffprobe 可执行文件路径，留空则自动搜索",
    "paths.logs_dir": "日志目录，按小时切文件：YYYY-MM-DD-HH.log",
    # proxy
    "proxy.enabled": "是否启用代理（访问 Gemini 等需要）",
    "proxy.url": "代理地址，如 socks5://localhost:1080",
    # server
    "server.api_token": "Web UI API 访问令牌；留空也会自动生成，本地访问同样需要令牌",
    "server.task_retention_days": "任务中心历史保留天数，仅清理已结束的任务",
    "server.task_max_terminal_tasks": "任务中心最多保留的已结束任务数量",
    "server.task_cleanup_interval_min": "任务中心清理间隔（分钟）",
    "server.access_log_mode": "HTTP 访问日志级别：off 关闭，errors 仅错误/慢请求，api 仅业务 API，all 记录全部",
    "server.access_log_slow_ms": "慢请求阈值（毫秒），超过该耗时的请求一定会记录",
    "server.access_log_body_bytes": "请求/响应体日志上限（字节），0 表示不记录，最大 4096",
    "server.log_retention_days": "保留最近多少天的小时日志，0 表示永久保留",
    # global credential metadata (values live in keyring / .env / environment)
    "credentials": "全局凭证元数据（来源、环境变量名等）；具体值存于系统钥匙串、.env 或继承环境",
    "credential_service": "运行时凭证解析服务；仅内存使用，不写入配置文件",
    # ai
    "ai.context": "项目特定背景信息，每次 AI 调用前自动注入到提示词前面",
    "ai.providers": "AI 厂商配置列表，每个厂商可独立设置 API 密钥、地址等",
    "ai.default_tasks": "全局默认 AI 任务绑定；没有单独配置的项目会自动沿用",
    "ai.tasks": "AI 任务配置，每个步骤可指定使用哪个厂商和模型",
    # ai.providers.*
    "ai.providers.{name}.name": "提供方名称，作为任务绑定引用的标识",
    "ai.providers.{name}.type": "AI 厂商类型：gemini（多模态视频理解）或 openai（纯文本兼容接口）",
    "ai.providers.{name}.credential_ref": "凭证条目的引用名，指向 config.yaml 中 credentials 的登记项",
    "ai.providers.{name}.api_key_env": "API 密钥的环境变量名（如 GEMINI_API_KEY），而非密钥本身",
    "ai.providers.{name}.api_key": "API 密钥（直接填入，优先级低于 api_key_env）",
    "ai.providers.{name}.base_url": "API 基础地址，OpenAI 兼容接口需要填写",
    "ai.providers.{name}.poll_interval_sec": "Gemini 文件处理状态轮询间隔（秒）",
    "ai.providers.{name}.retry_attempts": "额外重试次数（默认 2，总计尝试 3 次）",
    "ai.providers.{name}.timeout_sec": "该提供方所有 HTTP 请求的超时时间（秒），默认 120；"
    "兼容接口、Gemini 文件处理等请求均适用",
    "ai.providers.{name}.max_tokens": "单次生成最大 token 数；0 = 不限制（由模型/服务端决定，规划类任务推荐）",
    "ai.providers.{name}.file_wait_timeout_sec": "Gemini 文件处理等待超时（秒），默认 300",
    "ai.providers.{name}.model_prices": "按模型名设置的 token 单价映射（USD / 100 万 token），覆盖提供方级旧字段",
    "ai.providers.{name}.video_upload_max_mb": "Gemini 视频上传上限（MB），超过则先压缩",
    "ai.providers.{name}.prompt_price_per_1m_usd": "每 100 万 prompt token 的美元单价（0 = 不估算费用）",
    "ai.providers.{name}.completion_price_per_1m_usd": "每 100 万 completion token 的美元单价（0 = 不估算费用）",
    "ai.providers.{name}.models": "该厂商支持的模型名称列表（如 gemini-2.5-flash），用于任务绑定的下拉选择",
    "ai.providers.{name}.capabilities": "能力标签列表。video=视频理解，text=文本生成，"
    "reasoning=推理模型（或 reasoning:模型ID），推理模型不发送 temperature/max_tokens",
    "ai.providers.{name}.requests_per_minute": "每分钟最多调用次数，0 为不限流",
    # ai.tasks.*
    "ai.tasks.{name}.provider": "此任务使用的 AI 厂商名称（在 providers 中定义）",
    "ai.tasks.{name}.model": "模型名称，如 gemini-2.5-flash、deepseek-flash",
    "ai.tasks.{name}.temperature": "此任务的采样温度（0-2，越低越稳定）；留空使用模型默认值",
    # Per-task timeout overrides the provider timeout; it is not OpenAI-only.
    "ai.tasks.{name}.timeout_sec": (
        "此任务的 HTTP 超时时间（秒）；留空沿用 provider 的超时设置。规划等长输出任务建议单独放宽"
    ),
    "ai.debug_print_prompt": "调试用：设为 true 时在每次 AI 调用前打印完整 prompt 到控制台（含上下文注入）",
    "ai.provider_ttl_min": "已缓存的 AI 提供商过期间隔（分钟），超时后自动关闭重建。0 为永不过期",
    # compress
    "compress.target_size_mb": "压缩体积预算（MB）；0 为 CRF 模式。短片按预算计算，长片受最低码率保护",
    "compress.max_width": "压缩后视频最大宽度（像素），高度按比例缩放；默认 1280 便于识别招牌文字，640 用于省空间",
    "compress.min_video_kbps": "视频最低目标码率（kbps），长片避免画面细节不足",
    "compress.max_video_kbps": "视频最高目标码率（kbps），短素材避免码率无限升高",
    "compress.fps": (
        "压缩后视频帧率；默认 3，与分析模型约 3 fps 的采样率一致。三档参考："
        "5 适合长片与省空间，3 为默认，30 适合高速运动或更细的镜头边界；高于 15 收益有限"
    ),
    "compress.codec": "视频编码器，默认 libx264",
    "compress.crf": "CRF 压缩质量（0-51，越小质量越高，文件越大）",
    "compress.remove_audio": "是否移除音频（默认保留单声道 AAC 音频，64 kbps）",
    # analyze
    "analyze.compressed_subdir": "压缩视频存放的子目录名",
    "analyze.texts_subdir": "AI 分析结果（文案）存放的子目录名",
    "analyze.skip_existing": "全局跳过开关：跳过已处理的文件（影响所有步骤）",
    "analyze.max_analyze_duration_min": "整片硬顶（分钟），超过则跳过分析。0 不限制。长片主要由 window_max_min 控制",
    "analyze.window_max_min": "AI 分析单窗最长分钟数；长片通过 Gemini 时间窗分析后合并",
    "analyze.window_overlap_sec": "相邻分析窗重叠秒数，用于边界去重",
    "analyze.media_resolution": "Gemini 视频分析分辨率：low / medium / high；默认 medium，长片建议配合 5 分钟窗口",
    "analyze.max_workers": "AI 分析并发数（ThreadPoolExecutor），默认 2，1=串行",
    "analyze.timezone": "按拍摄时间划分天数所用时区（IANA 名称如 Asia/Shanghai 或固定偏移 +08:00；留空使用系统时区）",
    "analyze.use_gpmf": "将原片旁 .gpmf.json / GPMF 探测摘要注入 AI 分析上下文（默认开启；无 GPS 时静默跳过）",
    # naming
    "naming.index_width": "文件名中索引编号的位数（如 3 表示 001）",
    # ui
    "ui.language": "界面语言：zh-CN（中文）或 en（English）",
    "ui.desktop_notifications": "页面在后台时发送系统通知；默认关闭，通知中心记录不受影响",
    # script
    "script.scripts_subdir": "口播文案存放的子目录名",
    "script.template_file": "口播文案模板文件路径",
    "script.target_words": "单条口播文案的字数上限；短素材会按 timeline 时长自动缩短",
    # plan
    "plan.plans_subdir": "剪辑规划存放的子目录名",
    "plan.max_clips_per_day": "每日 vlog 最多使用的不同素材数（同一素材可拆成多个不重叠片段）",
    "plan.max_segments": "每日 vlog 最终 sequence 的最大片段数，包含同一素材的多个切片",
    "plan.target_duration_sec": "每日 vlog 目标时长（秒）",
    "plan.use_transcripts": "规划时是否注入语音转录内容作为参考",
    "plan.max_timeline_rows_per_clip": "每个素材注入规划的最多时间轴行数（0=不限制）",
    "plan.max_key_moments_per_clip": "每个素材注入规划的最多关键瞬间数（0=不限制）",
    "plan.max_candidate_clips": "超过该素材数时先进行候选筛选（0=关闭）",
    "plan.visual_transition_review": "规划完成后用 Gemini 对比相邻片段首尾帧，复核转场方式（默认关闭）",
    "plan.min_segment_sec": "最终时间轴单个片段的最短时长（秒）；片段必须完整覆盖所选关键瞬间",
    # export
    "export.canvas_ratio": "导出画布比例：16:9、9:16 或 1:1；必须用引号包裹，否则 YAML 会把 16:9 解析为数字",
    "export.output_subdir": "兼容旧版导出的子目录名（已弃用，仅用于读取旧配置）",
    "export.jianying_draft_dir": "剪映草稿目录，用于导出时写入草稿",
    "export.auto_copy_draft": "导出后是否自动复制剪映草稿",
    # whisper
    "whisper.enabled": "是否启用语音转录（需安装 faster-whisper）",
    "whisper.model_size": "Whisper 模型大小。small（快速）、medium（平衡）、large-v3（高精度）",
    "whisper.language": "转录语言。zh（中文）、en（英文）、auto（自动检测）",
    "whisper.device": "计算设备。auto（自动）、cpu（CPU）、cuda（GPU）",
    "whisper.engine": "ASR 引擎。local 使用本地 faster-whisper；选择云端引擎（如 aliyun）需在 .env 中配置对应 API Key",
    "whisper.max_segments_per_clip": "每段视频最多取前 N 条转录结果注入规划",
    "whisper.cache_dir": "Whisper 模型缓存目录，留空使用程序默认路径",
    "whisper.transcripts_subdir": "转录结果存放的子目录名",
    "whisper.hf_endpoint": "HuggingFace 镜像地址。国内推荐 hf-mirror.com，留空用官方",
    "whisper.poll_timeout_sec": "云端 ASR 轮询等待上限（秒），0 = 使用引擎默认（1800 秒）",
    # preview.subtitles
    "preview.subtitles.enabled": "plan 预览是否显示字幕",
    "preview.subtitles.mode": "字幕显示模式: auto | multi | scroll",
    "preview.subtitles.max_lines": "多行模式下最多同时显示行数",
    "preview.subtitles.max_len_per_line": "每行最大字数",
    "preview.subtitles.min_font_size": "自动缩字号时最小字号 (px)",
    "preview.subtitles.scroll_speed": "滚动模式下滚动速度 (px/s)",
    "preview.subtitles.font_size": "字幕字号 (px)",
    "preview.subtitles.font_family": "字幕字体族 (空=跟随系统)",
    "preview.subtitles.font_color": "字幕文字颜色",
    "preview.subtitles.background": "字幕背景 (rgba)",
    "preview.subtitles.outline": "字幕描边样式",
    "preview.subtitles.pos_x": "字幕水平位置 (占播放器宽 %，0~100)",
    "preview.subtitles.pos_y": "字幕垂直偏移 (自播放器底部 %，0=底部)",
}
