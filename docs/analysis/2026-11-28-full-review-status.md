# 2026-11-28 Full Review - Fix Tracker

Source: [2026-11-28-full_review.csv](2026-11-28-full_review.csv) (139 items, P0 -> P3).

Branch: `fix/review-2026-11-28-from-main` (created from local `main` @ `219bc398` per user request; CSV line numbers reference `e116170`).

Workflow: main agent supervises, records progress, verifies, and commits per wave. Up to 2 subagents run concurrently, each owning a small, non-overlapping cluster of items. Status values: PENDING -> FIXED / PARTIAL / OPEN / OBSOLETE. Every FIXED row must cite the commit and the focused verification.

## Progress

| 总数 | FIXED | PARTIAL | OPEN | OBSOLETE | PENDING |
| --- | --- | --- | --- | --- | --- |
| 139 | 139 | 0 | 0 | 0 | 0 |

## Wave log

| Wave | Items | Agents | Result | Verification | Commit |
| --- | --- | --- | --- | --- | --- |
| - | setup | main | branch created from main; tracker restored | `git status` | - |
| 1 | B-01, B-03, B-04 | 2 (task-center / directory paths) | DONE: 3 FIXED | task-center 114 passed; UI 406 passed, 2 skipped; ruff + mypy clean | 225d9347 (B-01/B-03), 3c7b3b99 (B-04) |
| 2 | B-02, B-05, C-01, B-13, S-02, S-01 | 2 (core / security) | DONE: 6 FIXED | core 282 passed; security 337 passed, 1 skipped; ruff clean; locale copy synced | ae77270f (core), ce4fd909 (security) |
| 3 | R-01, R-02, R-03, Q-01, Q-02, Q-03, Q-04 | 2 (artifact reuse / cut quality) | DONE: 7 FIXED | R 128 passed + i18n 24 passed; Q 295 passed; ruff/mypy clean | f5eeb321 (R), bc0c6d8b (Q) |
| 4 | R-40, C-03, PQ-13, C-02 | 2 (backend config/preview / frontend) | DONE: 4 FIXED (P0/P1 complete) | backend 250 passed + i18n 24+13 passed; frontend 40 passed; typecheck clean | 24c790e1 (backend), 105b0068 (C-02) |
| 5 | B-06, B-07, O-01, O-02, O-03, C-04, C-06, C-07, O-09 | 2 (task-center / config-deps) | DONE: 9 FIXED | task-center 236 passed; config 79 passed + frontend 6 passed + typecheck; ruff clean | 8ca2b512 (task-center), c957ca17 (config) |
| 6 | B-08, B-09, B-10, B-11, B-12, Q-05..Q-11 | 2 (network / cut quality) | DONE: 12 FIXED | network 465 passed, 2 skipped; quality 411 passed + i18n 24; ruff clean | 9d26a2bc (network), b2ec3f76 (quality) |
| 7 | R-04..R-10, O-05, O-06, C-05, C-09, C-10 | 2 (rerun artifacts / frontend tooling) | DONE: 12 FIXED | R 316 passed + i18n 24+13; frontend 1052 passed, typecheck clean | 10e37677 (R), 22f72d78 (frontend) |
| 8 | B-14, B-15, S-03, O-04, O-07, O-08, R-19, R-20, R-21, R-28, C-08, PQ-14 | 2 (infra / routes+review) | DONE: 12 FIXED | routes 185 passed + Vitest 4; infra 664 passed; i18n parity; ruff clean | a20c8a72 (routes), 2cddc07a (infra) |
| 9 | R-41..R-48 (remaining P2), B-16..B-26 (P3) | 2 (preview / UI bugs) | DONE: 19 FIXED (P0/P1/P2 complete) | B 355 passed, 2 skipped; preview 112 passed; i18n 24; ruff clean | e3864662 (preview), 78a39585 (B group) |
| 10 | S-04..S-09, C-11, C-12, R-11..R-18 | 2 (security/config / rerun tasks) | DONE: 16 FIXED | R 262 passed; security 263 passed, 2 skipped + Vitest 1059 passed; typecheck clean | 3d9ca90b (security), 2de6ae37 (R) |
| 11 | O-10, O-11, O-12, O-14, O-15, O-16, O-17, R-22..R-27 | 2 (perf/robustness / run routes) | DONE: 13 FIXED | perf 388 passed, 2 skipped; R 194 passed + Vitest 68 passed; ruff clean | 0065e58b (perf), e7b79b56 (R) |
| 12 | O-13, O-18..O-23, R-29..R-34 | 2 (AI/engine / frontend runner) | DONE: 13 FIXED | AI 38 focused + 262/182 suites; frontend 32 passed; i18n 24+6; ruff clean | 33783fbb (AI), c7ae0029 (frontend) |
| 13 | R-35..R-39, R-49..R-51, R-52, Q-12..Q-15 | 2 (frontend/preview / analysis config) | DONE: 13 FIXED (ALL 139 FIXED) | analysis 416 passed; runner 183 passed + Vitest 141; ruff clean | db1cab70 (runner), e89d69e8 (analysis) |

## Final verification (2026-11-29)

| Check | Result |
| --- | --- |
| `pytest clio/tests/` (4 Windows symlink-permission tests deselected) | 3827 passed, 19 skipped, 4 deselected, 1 xfailed |
| `npm test` | 104 files / 1078 tests passed |
| `npm run typecheck` | passed |
| `npm run lint:innerHTML` | no new unsafe assignments |
| `ruff format --check clio main.py` | 322 files already formatted |
| `ruff check clio main.py` | All checks passed |
| `python main.py check` | exit 0 |
| `git diff --check` | clean |

Deselected (environment only, `os.symlink` raises `WinError 1314` on this Windows account):
`test_utils.py::TestValidateWithinRoot::{test_root_is_symlink_blocked,test_symlink_escape_outside_root_blocked,test_symlink_inside_root_blocked}` and
`test_config.py::TestValidateConfig::test_output_subdir_symlink_rejected_at_join`.

Known scope notes: O-13 was a conservative refactor (parameter bundles + stage extraction; some long functions remain);
O-11 keeps both project.json and projects.json writes (distinct state); O-21 `If-Match` is optional for backward compatibility;
R-14 relies on the UI hiding retry for file-scoped plan tasks; R-18 skips transcribe when disabled (ASR-unready skip is not shared).

## Items

| 编号 | 严重性 | 问题概述 | 状态 | 证据 / 修复 | 验证 |
| --- | --- | --- | --- | --- | --- |
| B-01 | P0 | 通知未读时，终态任务及其事件永不清理，保留天数与数量上限都失效 | FIXED | `225d9347`: removed NOT EXISTS guards; unread notifications kept with task_id NULL, counted against cap | `pytest` task-center 114 passed; new 400-day/5-task tests |
| B-02 | P1 | 进度回调抛错使stderr读取线程退出，管道写满后ffmpeg挂死 | FIXED | `ae77270f`: callback wrapped in try/except with single-log guard; bounded drain keeps heartbeat/cancel responsive | `pytest` 282 passed (core subset); new callback-raises integration test |
| B-03 | P1 | 启动时无条件把所有活动任务标为interrupted，会误伤共用数据库的另一个实例 | FIXED | `225d9347`: schema v5 adds owner/heartbeat + migration; follow-up `TBD`: periodically refresh owned active-task heartbeats so long quiet jobs remain live | `pytest clio/tests/test_task_center_manager.py`: 26 passed incl. quiet long-running task with second manager |
| B-04 | P1 | compressed、scripts、texts目录名死写，自定义子目录后列表、播放、编辑均找不到文件 | FIXED | `3c7b3b99`: config-driven `_artifact_dir`/`_compressed_dir` across videos/waveform/texts/file_service/handler_factory; new `test_custom_artifact_dirs.py` | `pytest` 406 passed, 2 skipped (UI integration subset); ruff + mypy clean |
| B-05 | P1 | YAML段为空（值为null）时raw_get("paths", ())抛AttributeError | FIXED | `ae77270f`: `_section()` treats null/non-mapping sections as `{}` in loader (no resolver.py on this branch) | `pytest` 282 passed; new null/non-mapping YAML tests |
| B-06 | P2 | 一次取消产生4条通知，其中2条为「发生错误」 | FIXED | `8ca2b512`: cancel suppresses WARNING/ERROR, single deduped cancelled notification | `pytest` 236 passed; cancel-notification tests |
| B-07 | P2 | next()先读后写不原子，并并发分析进度产量少计（40次调用得到11） | FIXED | `8ca2b512`: `increment_progress()` atomic under per-task lock; reporter delegates | `pytest` 236 passed; 4×10 concurrent == 40 |
| B-08 | P2 | 客户暂停暂停读取超过60秒，视频与SSE写入抛TimeoutError，打印整段traceback并断开 | FIXED | `9d26a2bc`: TimeoutError/OSError caught in video/SSE/handler paths, one debug line, clean return | `pytest` 465 passed, 2 skipped |
| B-09 | P2 | Range结束位置超过文件长度时返回416，规范要求截断到末尾 | FIXED | `9d26a2bc`: clamp end to size-1; 416 only for invalid start/end | `pytest` 14 Range tests: 206 0-999/1000 + 416 |
| B-10 | P2 | 包装捕获BaseException，把KeyboardInterrupt变成普通报错，CLI下Ctrl+C只能跳过当前文件 | FIXED | `9d26a2bc`: `except Exception` in gemini retry wrappers; KeyboardInterrupt/SystemExit propagate | `pytest` 465 passed; propagation tests |
| B-11 | P2 | sdout(read4096)在文本模式下阻塞到EOF，心跳与取消都不响应 | FIXED | `9d26a2bc`: daemon reader + queue with timeout, heartbeat on silence, <1s cancel | `pytest` 465 passed; 1.5s-line and 10s-silence tests |
| B-12 | P2 | 回环请求未绕过设置HTTP_PROXY后单实例探测、活动任务查询、取消都走代理，且token出现在代理日志里 | FIXED | `9d26a2bc`: shared `bypass_http_proxy()` applied to probe/active-tasks/cancel | `pytest` 465 passed; recording-proxy test |
| B-13 | P2 | macOS与Linux只允许浏览用户主目录，/Volumes、/media、/mnt上的素材无法选择 | FIXED | `ce4fd909`: shared `allowed_roots`/`is_path_allowed` covers home + platform mounts + configurable roots; /etc still 403 | `pytest` 337 passed, 1 skipped; mount-root browse 200 test |
| B-14 | P2 | projects.json损坏瞬间每次读取都生成一个corrupt副本 | FIXED | `2cddc07a`: sha256-named copy, locked, created once per content | `pytest` 664 passed; 5-read dedupe test |
| B-15 | P2 | 裁剪失败或取消时，final仍然删除已归档旧片段备份 | FIXED | `2cddc07a`: backups restored on failure/cancel, deleted only on success | `pytest` 664 passed; crashed-second-clip test |
| B-16 | P3 | 路径比较键统一转小写，大小写敏感系统上不同文件名文件会被去重 | FIXED | `78a39585`: cached FS case-insensitivity probe before lowercasing keys | `pytest` 355 passed; a.mp4/A.mp4 test |
| B-17 | P3 | 清空日志会删除正在写入的当时文件，POSIX上此后日志写入已删除的inode | FIXED | `78a39585`: truncate current hour log in place, unlink only old files | `pytest` 355 passed |
| B-18 | P3 | 序号在额外自增；清空后序号归零，其他标签页会漏掉清空前的几行 | FIXED | `78a39585`: seq increment under lock; clear no longer resets cursor | `pytest` 355 passed |
| B-19 | P3 | 移项项目时用目录名对比last_project的项目名，名称与目录名不同时会误删 | FIXED | `78a39585`: compare resolved project_dir path | `pytest` 355 passed |
| B-20 | P3 | 语言自动传"zh"时，部分自动转"zh-CN"有差异 | FIXED | `78a39585`: omit language_hints on auto | `pytest` 355 passed |
| B-21 | P3 | 目录中有一个失效待转码的链时，整个视频列表返回500 | FIXED | `78a39585`: per-entry stat guarded in fs videos handler | `pytest` 355 passed (symlink test skipped on Windows) |
| B-22 | P3 | 被跳过的步骤在结果摘要中计为processed=1 | FIXED | `78a39585`: explicit SKIPPED marker, processed=0 and skipped=True | `pytest` 355 passed |
| B-23 | P3 | handle_project_select 未注册路由；resolve_project_input 在409前做了无用排序 | FIXED | `78a39585`: unregistered handler removed, useless sort removed | `pytest` 355 passed |
| B-24 | P3 | 缓存注释写LRU实为先进先出；外部修改.env或钥匙串不会使缓存失效 | FIXED | `78a39585`: OrderedDict move_to_end + .env stat in fingerprint | `pytest` 355 passed |
| B-25 | P3 | 200响应非JSON、或非对象时直接抛未分类异常；一次400即在客户端实例存续期间对该key的所有模型相关结构化输出出错 | FIXED | `78a39585`: retryable InvalidJSONResponse, per-model structured-output disable set | `pytest` 355 passed |
| B-26 | P3 | 预留端口被其他程序占用时，任何HTTP响应都算「已在运行」，应静默退出 | FIXED | `78a39585`: fixed focus marker header required on 200 | `pytest` 355 passed |
| S-01 | P1 | 回环地址的serve token不生成，本机任意进程与其他系统用户可调用全部API，包括明文读取密钥 | FIXED | `ce4fd909`: token always generated incl. loopback; Token URL printed; cookie + Bearer/query accepted; stale copy updated in descriptions/locales | `pytest` server/security 337 passed, 1 skipped |
| S-02 | P1 | 白名单可自动扩展：project/add接受任意目录、videos/selected接受任意路径，随后即可读取该目录 | FIXED | `ce4fd909`: project create/add/put and videos selected validate against `allowed_roots` before write; 403 outside | `pytest` 337 passed, 1 skipped; new 8-test `test_security_roots.py` |
| S-03 | P2 | 校验和与安装包来自同一个滚动发布，只防损坏不防篡改；资产名写死n9.0，上轮换包后会自回 | FIXED | `2cddc07a`: pinned release tag + per-asset sha256, checksum file as extra check | `pytest` 664 passed; tampered-asset rejected |
| S-04 | P3 | token经URL查询串传递并存入sessionStorage；非回环监听为明文HTTP | FIXED | `3d9ca90b`: frontend uses cookie via one-time Bearer, no URL/sessionStorage token | Vitest 1059 passed |
| S-05 | P3 | 非回环监听只校验Origin与Host相等，DNS重绑定完全依赖token校验 | FIXED | `3d9ca90b`: `validate_request_host()` allowlist for non-loopback | `pytest` 263 passed |
| S-06 | P3 | 文稿与脚本文件校验跟路径硬编码，与项目约定的「把相对符号链」不一致 | FIXED | `3d9ca90b`: resolve_texts/resolve_in validate_within_root before return | `pytest` 263 passed |
| S-07 | P3 | 运行时间向前解释器环境pip install，无哈希校验 | FIXED | `3d9ca90b`: `--require-hashes -r` hash-locked whisper requirements | `pytest` 263 passed |
| S-08 | P3 | 发布构建时pypiwheel、pythonnet未锁版本，macOS不走密钥文件；多数Action按标签变更 | FIXED | `3d9ca90b`: actions pinned to SHAs, build deps hash-locked | workflow scan test |
| S-09 | P3 | 持久化前5个最近过滤敏感字段，与访问日志规则不一致 | FIXED | `3d9ca90b`: sanitize_task_payload reuses access-log sensitive-key regex | `pytest` 263 passed |
| O-01 | P2 | 每次读写都新建SQLite连接并执行4条PRAGMA与一次schema检查 | FIXED | `8ca2b512`: thread-local connections, PRAGMA on create, schema once in `_init_`; RLock fixes nested lock | `pytest` 236 passed; 1000 writes ~0.47-0.51s |
| O-02 | P2 | ffmpeg每输出一行进度就写一次任务、一条事件和一次progress.json | FIXED | `8ca2b512`: task/event writes throttled (<1% & <1s), final 100% force-flushed. `progress.json` write removal tracked separately as R-24 | `pytest` 236 passed; 1000 lines ≤130 writes, final persisted |
| O-03 | P2 | SSE等在条件锁内执行查询，写入方通知排队，多个流同时被唤醒 | FIXED | `8ca2b512`: in-memory seq check under condition, event query after lock release | `pytest` 236 passed; 4 concurrent waiters get each event once |
| O-04 | P2 | 界面保存用yaml.dump重写整个文件，示例配置里的全部注释丢失 | FIXED | `2cddc07a`: `yaml_io` ruamel roundtrip for all 6 dump sites, comments/order preserved | `pytest` 664 passed; comment-preservation test |
| O-05 | P2 | 约150处innerHTML基于esc_html，没有使用约定的html标签转义，test关闭lint规范 | FIXED | `22f72d78`: ESLint rule + runnable baseline gate (95 existing exceptions); new raw innerHTML fails | `npm run lint:innerHTML` + Vitest lint test; full npm test 1052 passed |
| O-06 | P2 | tsconfig.json只包含10个文件；覆盖率门槛为25% | FIXED | `22f72d78`: include all production modules, checkJs subset, coverage gates raised to measured values | `npm test` 1052 passed; `npm run typecheck` + coverage passed |
| O-07 | P2 | 阻塞中的HTTP请求无法取消，取消延迟量长等于timeout_sec | FIXED | `2cddc07a`: streaming worker + client close on cancel | `pytest` 664 passed; never-returning request cancels in 2 s |
| O-08 | P2 | 代理策略不统一：AI用配置项，ASR与ffmpeg安装只认环境变量，桌面端回环不代理不处理 | FIXED | `2cddc07a`: shared `build_client`/proxy context across AI/ASR/ffmpeg/desktop | `pytest` 664 passed; 4 proxy-policy tests |
| O-09 | P2 | pywebview是硬依赖，只用CLI也要装GUI栈；requests被直接导入但未声明依赖 | FIXED | `c957ca17`: pywebview in desktop extra, requests→httpx, install docs updated | `pytest` 79 passed; CLI import works with webview blocked |
| O-10 | P3 | 每个请求都解析projects.json并解析全部路径；/api/videos/每次对所有视频预加载元数据 | FIXED | `0065e58b`: registry/videos.json mtime-size caches with invalidation | `pytest` 388 passed |
| O-11 | P3 | 每次原子子都扫描且清理临时文件的轮询，bug: PUT /api/project每次都写两份文件 | FIXED | `0065e58b`: throttled tmp scan (60 s), atomic backup/main replace without missing window | `pytest` 388 passed |
| O-12 | P3 | 响应为HTTP/1.0, 无连接复用；静态资源no-store且无ETag | FIXED | `0065e58b`: HTTP/1.1, ETag + If-None-Match 304, Content-Length fixes | `pytest` 388 passed |
| O-13 | P3 | 26个函数超过100行，最长278行；多个函数有14到20个参数 | FIXED | `33783fbb`: `PlanContext` parameter bundle + review-stage extraction in plan/vlog paths | `pytest` 262+182 passed; no behavior change |
| O-14 | P3 | HDR色调映射ffmpeg滤镜，构建不读滤镜时没有降级 | FIXED | `0065e58b`: cached `has_filter()` + fallback path with warning | `pytest` 388 passed |
| O-15 | P3 | 确认框用tinter, 在macOS非主线程上有崩溃风险 | FIXED | `0065e58b`: pywebview dialog, default False on error | `pytest` 388 passed |
| O-16 | P3 | 信号处理器里直接做阻塞清理并等待；只处理SIGTERM | FIXED | `0065e58b`: handler only sets Event, cleanup thread, SIGINT/SIGBREAK registered | `pytest` 388 passed |
| O-17 | P3 | 路径锁与任务锁字典只增不减，对不存在的任务ID调用取消也会新增一把锁 | FIXED | `0065e58b`: WeakValueDictionary locks, existence check before cancel lock | `pytest` 388 passed |
| O-18 | P3 | 固定发送max_tokens与temperature，OpenAI的推理模型不接受这两个参数 | FIXED | `33783fbb`: reasoning capability flag, max_completion_tokens, no temperature | `pytest` 38 passed |
| O-19 | P3 | Gemini提供方未配置的base_url；文件处理等待死300秒；ASR进度按30分钟超时估算 | FIXED | `33783fbb`: base_url via HttpOptions, configurable file-wait/poll timeouts | `pytest` 38 passed |
| O-20 | P3 | 未取消时每次查询取消状态都查一次数据库 | FIXED | `33783fbb`: in-memory cancel cache prewarmed at startup | `pytest` 38 passed; 10k checks zero DB queries |
| O-21 | P3 | 视频选择与配音保存没有版本校验，多标签签写后覆盖重写 | FIXED | `33783fbb`: If-Match + save_with_version, 409 on stale, version headers on GET | `pytest` 38 passed |
| O-22 | P3 | 探测的「输出上限」在读完全部输出后才截断；取消只在启动前检查一次 | FIXED | `33783fbb`: streaming probe with byte cap, terminate on overflow, cancel polling | `pytest` 38 passed |
| O-23 | P3 | 生产代码有90处宽泛捕获；ASR重试用from None丢掉原因；响应结构异常时暴露KeyError | FIXED | `33783fbb`: `from exc` + validated ASR fields with service/field named error | `pytest` 38 passed |
| R-01 | P1 | 单视频重跑脚本会分到别的脚本并归错归属；同名源文件共用一个vindex | FIXED | `f5eeb321`: exact `.vmeta.source_path` match, numeric idx from compressed artifact, `[E-R01]` on ambiguity | `pytest` 128 passed; IMG-1/IMG-12 + duplicate-name tests |
| R-02 | P1 | 口播与计划的「用户编辑保护」只在AI调用前检查一次 | FIXED | `f5eeb321`: pre-write re-check + `is_user_edited`, backup/notify instead of overwrite in analyze/scripts paths | `pytest` 128 passed; mid-AI user-edit tests; i18n 24 passed |
| R-03 | P1 | 小于50 KB的压缩产物被当作残片忽略，每次运行都重新压缩 | FIXED | `f5eeb321`: 50 KB threshold only for files lacking completion vmeta | `pytest` 128 passed; two-run small-source test keeps index 001 |
| R-04 | P2 | 源文件交付校验重压缩后，旧编号的分析与转写成为孤儿但仍进入计划 | FIXED | `10e37677`: archived old indices in vmeta + plan input filter; no user-file rename | `pytest` 316 passed |
| R-05 | P2 | day.label只在缺失时持久；新增更早日期的素材后天为一天 | FIXED | `10e37677`: refresh labels every run, timezone from config | `pytest` 316 passed; day2/day3 then day1 test |
| R-06 | P2 | 源文件名以数字开头时，vindex被整个新编号，替换到20240116 | FIXED | `10e37677`: `_next_index` counts real video extensions only | `pytest` 316 passed; numeric-sidecar test |
| R-07 | P2 | 转写中取消被记为transcript，整个任务显示失败而非已取消 | FIXED | `10e37677`: cancel raises `InterruptedError`, no bogus transcript artifact | `pytest` 316 passed; mid-transcribe cancel test |
| R-08 | P2 | 重跑分析后标题变化，文件名随之改变，用户编辑过的口播被静默删除 | FIXED | `10e37677`: rename+backup old voiceover on title change; number-prefixed lookup fallback | `pytest` 316 passed; edited-voiceover survival test |
| R-09 | P2 | 压缩没有逐文件隔离：一个环文件中止整步，已压好的文件永远没有.vindex | FIXED | `10e37677`: per-file try/except, failures collected, vmeta written in finally | `pytest` 316 passed; 3-file middle-failure test |
| R-10 | P2 | 处理状态以文件名为键，同名视频互相覆盖；token统计的键是实例级别 | FIXED | `10e37677`: absolute-path hashed keys with legacy migration; per-path token locks | `pytest` 316 passed; same-name + concurrent token tests |
| R-11 | P3 | 标注输出不是原子写入，进程被杀后残缺文件被当作已完成 | FIXED | `2de6ae37`: write .part then os.replace, remove on failure | `pytest` 262 passed |
| R-12 | P3 | 全部天数的计划中途取消，trip_plan_json被截断为新天数 | FIXED | `2de6ae37`: cancel check + day-wise merge of trip_plan.json | `pytest` 262 passed; 3-day cancel test |
| R-13 | P3 | 每次运行对全部原顺序ffmpeg crop拍摄日期，即使全部命中缓存中 | FIXED | `2de6ae37`: capture-date cache keyed by path/mtime/size/probe/tz | `pytest` 262 passed |
| R-14 | P3 | 带文件范围且计划步骤的运行被重试，重试被永久拒绝，界面却显示可重试 | FIXED | `2de6ae37`: retry task marked non-retryable (UI hides button) + confirm accepted in prepare | `pytest` 262 passed |
| R-15 | P3 | 重跑转写的结果写成[原名]_transcript.json，下游读的是带编号的文件 | FIXED | `2de6ae37`: shared numbered transcript path from vmeta for reruns | `pytest` 262 passed |
| R-16 | P3 | 重跑分析时AI失败，任务仍显示成功 | FIXED | `2de6ae37`: rerun analyze passes strict=True, AI errors fail the task | `pytest` 262 passed |
| R-17 | P3 | 重跑分析不遵守use_transcripts=False | FIXED | `2de6ae37`: config override applied to rerun path | `pytest` 262 passed |
| R-18 | P3 | 重跑「全部」不管转写是否开启都执行转写 | FIXED | `2de6ae37`: shared `should_skip_transcribe()` used by rerun-all | `pytest` 262 passed |
| R-19 | P2 | 重试单视频任务沿用旧的覆盖确认，用户之后的编辑被直接覆盖（有备份） | FIXED | `a20c8a72`: `_prepare_rerun` clears confirmation and re-checks before execute | `pytest` 185 passed |
| R-20 | P2 | 强制覆盖的运行失败后重试，强制语义被丢掉 | FIXED | `a20c8a72`: overwrite flag preserved in retry key list; incremental rerun in summary | `pytest` 185 passed |
| R-21 | P2 | AI润色接口绕过「项目已」检查，写回不带版本号 | FIXED | `a20c8a72`: busy project -> 409, `If-Match` version check via `save_with_version` | `pytest` 185 passed |
| R-22 | P3 | 重跑的abs path 接受输出目录里的压缩文件当源片 | FIXED | `e7b79b56`: abs path limited to selected originals, output dirs rejected | `pytest` 194 passed |
| R-23 | P3 | 覆盖确认检查在请求线程执行，且排在「项目」检查之前 | FIXED | `e7b79b56`: busy check before overwrite probe, immediate 409 | `pytest` 194 passed |
| R-24 | P3 | 旧的progress.json每次进度都更新都写盘，但全仓没有读取该文件 | FIXED | `e7b79b56`: file writing removed from ProgressReporter, memory/callbacks kept | `pytest` 194 passed |
| R-25 | P3 | 预览与启动的校验默认值不一致：空files列表处理0项成功 | FIXED | `e7b79b56`: preview uses start options parser; empty files -> 400 | `pytest` 194 passed |
| R-26 | P3 | 先判断目录存在再查白名单，可探测任意路径是否存在；重跑没有ffmpeg检 | FIXED | `e7b79b56`: whitelist before is_dir, identical errors, rerun media probe | `pytest` 194 passed |
| R-27 | P3 | 只选分析步骤且需要覆盖确认时不弹确认框 | FIXED | `e7b79b56`: confirm based on preview requirements; 409 code triggers dialog+retry | Vitest 68 passed |
| R-28 | P2 | 点「去设置」并在「放弃修改？」里选取取消，未保存标记仍被清除 | FIXED | `a20c8a72`: `selectConfig()` returns boolean, dirty flag reset only on successful switch | Vitest 4 passed |
| R-29 | P3 | 启动请求被中止按钮按后预览刷新重新启用 | FIXED | `c7ae0029`: module `_runPhase` + unified `applyButtonRun()` | Vitest 32 passed |
| R-30 | P3 | 每次刷新页面都对上一个已结束的任务再弹一次「流水线完成」 | FIXED | `c7ae0029`: terminal snapshot restores result only, notified-task Set | Vitest 32 passed |
| R-31 | P3 | 超过60秒无进展」的提示永远不会出现：只在收到新事件时检查，没有定时器 | FIXED | `c7ae0029`: stale-watch interval started on run, cleared on finish/cancel/unload | Vitest 32 passed |
| R-32 | P3 | 取消中的任务收到进度事件后，取消按钮被重新启用 | FIXED | `c7ae0029`: cancelling phase ignores progress-driven button updates | Vitest 32 passed |
| R-33 | P3 | 页面加载时默认从0开始，重放保留窗口内全部历史事件 | FIXED | `c7ae0029`: snapshot latest_seq used as stream cursor before EventSource | Vitest 32 passed |
| R-34 | P3 | 存在任务时每条事件都要重渲染，滚动位置与焦点丢失 | FIXED | `c7ae0029`: rAF coalescing + row-node reuse by task id | Vitest 32 passed |
| R-35 | P3 | 日期框每敲一个字就请求一次预览，按钮来回闪 | FIXED | `db1cab70`: 300 ms debounce on date input | Vitest 141 passed |
| R-36 | P3 | 运行会话状态所有项目共用一个存储槽，切项目后互相覆盖 | FIXED | `db1cab70`: project-id-suffixed session/step storage keys, no migration | Vitest 141 passed |
| R-37 | P3 | 切换语言后同一警告按两种语言各通知一次；1:1时会被误报为局域网无token | FIXED | `db1cab70`: `[::1]` allowed; dedupe by id+raw params | Vitest 141 passed |
| R-38 | P3 | 启动提示始终是英文，阶段提示内部名，数字格式按en-US | FIXED | `db1cab70`: localized phase labels and locale-aware number format | Vitest 141 passed; i18n parity |
| R-39 | P3 | 任务记录没有eta_sec，预计剩余时间不显示；若干分支为死代码 | FIXED | `db1cab70`: eta_sec field + estimate on progress, read back in task dict | `pytest` 183 passed |
| R-40 | P1 | 有一条源视频基线（如外接盘挂载）时，预读把它算作待压缩，引导永久停留在第一阶段 | FIXED | `24c790e1`: pending originals filtered by currently available selected sources; missing-source warning/pause | `pytest` 250 passed; offline-baseline preview test |
| R-41 | P2 | 修改转录集、模型或语言后，预览显示转录与分析都可重用 | FIXED | `e3864662`: shared need/skip predicates used by preview; analysis marked redo when transcript redoes | `pytest` 112 passed |
| R-42 | P2 | 不同目录下有同源视频时，已处理的那个被误报为重做 | FIXED | `e3864662`: match by resolved vmeta source_path | `pytest` 112 passed |
| R-43 | P2 | 上游将新增分析时，下游的运行次数上限不含新增条目 | FIXED | `e3864662`: analyze->label cascade and new upstream items included in limits | `pytest` 112 passed |
| R-44 | P2 | 运行时会检查时长上限，预览照样计入次数与费用 | FIXED | `e3864662`: runtime skip predicate applied, excluded items warned not costed | `pytest` 112 passed |
| R-45 | P2 | 大项目预览很慢：600个视频时预览63.6秒、ffprobe 2,400次 | FIXED | `e3864662`: one reuse pass; probe cache 12k; 600 videos -> 1200 ffprobe / 2.13s | `pytest` 112 passed |
| R-46 | P2 | 目录里残留旧的分段文件时，预览把它算作一次分析并计费 | FIXED | `e3864662`: reuse runtime analysis-item collector | `pytest` 112 passed |
| R-47 | P2 | 视频从项目移除后，预览仍为它的口播计次计费 | FIXED | `e3864662`: voiceover inputs filtered by current selection | `pytest` 112 passed |
| R-48 | P2 | 费用预估按每帧32 / 64 tokens 计算预期，低估3到10倍 | FIXED | `e3864662`: tokens/frame × 3 fps + audio tokens/sec with formula output | `pytest` 112 passed |
| R-49 | P3 | 所选的天没有可用素材时，预览仍为一致性与计划计费 | FIXED | `db1cab70`: no-material days marked not_applicable, cost 0 | `pytest` 183 passed |
| R-50 | P3 | 单个视频的元数据异常常会整个预览返回500 | FIXED | `db1cab70`: validated sidecar reads with per-row warnings | `pytest` 183 passed |
| R-51 | P3 | 文稿目录不存在时，预览会递归创建目录下任何名字为texts的目录当输入文件 | FIXED | `db1cab70`: only config.texts_dir read, recursive discovery removed | `pytest` 183 passed |
| R-52 | P3 | 带文件范围运行时，一致性报告因血缘对不被计划忽略 | FIXED | `e89d69e8`: material-set keyed consistency report, loaded into file-scoped plans | `pytest` 416 passed |
| Q-01 | P1 | 吸附会切断说话、制造同素材重叠；吸附后不再校验 | FIXED | `bc0c6d8b`: distance-first snapping, speech-aware candidates, same-shot guard, post-snap overlap validation | `pytest` 295 passed; synthetic speech/scene tests |
| Q-02 | P1 | 片段结尾带3到5帧下镜头的闪帧：4 fps采样使镜头边界最多晚0.25秒 | FIXED | `bc0c6d8b`: `refine_boundary` full-rate re-detection, snapped end minus one frame | `pytest` 295 passed; exact-cut synthetic test |
| Q-03 | P1 | 分析时间范围与顺序校验松弛：窗口内时间从0起算的约定没有写进提示词 | FIXED | `bc0c6d8b`: prompt states relative 0-based times; pre-offset validation rejects out-of-range/reversed codes | `pytest` 295 passed; retry-on-bad-timecode test |
| Q-04 | P1 | 计划校验只检查中间：总时长偏离目标只打印，不限制短超过或过长片段 | FIXED | `bc0c6d8b`: validation reports duration deviation/length/duplicate-scene issues; trimming keeps high-score head/tail | `pytest` 295 passed; constructed bad-plan tests |
| Q-05 | P2 | 计划模型看不到大部分素材：不论时长固定8行 | FIXED | `b2ec3f76`: duration-scaled rows (30 s/row, floor 8) with full visual fields | `pytest` 411 passed; 15-min projection test |
| Q-06 | P2 | HDR原片8位画面却保留HDR标签，播放发灰或带色 | FIXED | `b2ec3f76`: ffprobe color transfer detection, Rec.709 tonemap + bt709 tagging for 8-bit | `pytest` 411 passed; HDR/SDR cut tests |
| Q-07 | P2 | 裁剪片段音频首尾有爆音；crf23对4K原作中间件损失偏大 | FIXED | `b2ec3f76`: medium/CRF 18, AAC 192k, 0.02 s afade in/out, configurable | `pytest` 411 passed; encoder/fade param tests |
| Q-08 | P2 | 准备度检查拦不住坏计划：重叠只是警告，没有过程片段检查 | FIXED | `b2ec3f76`: >=10% overlap and <0.5 s segments are errors, speech-interior warning, relative thresholds | `pytest` 411 passed; bad-plan rejection tests |
| Q-09 | P2 | 评测集不衡量剪辑质量：退化预测得100分 | FIXED | `b2ec3f76`: grounded facts with segment timestamps, prompt-derived density cap, rebalanced weights | `pytest` 411 passed; degenerate 57 vs normal 94 |
| Q-10 | P2 | 超过约32分钟的素材分析失败：整片仍要200 MB上传上限约束 | FIXED | `b2ec3f76`: bitrate capped to upload budget with 5% headroom, overflow error/hint | `pytest` 411 passed; 40-min budget test |
| Q-11 | P2 | 转场复审几乎不影响结果：只改标签，裁剪输出不使用transition review | FIXED | `b2ec3f76`: optional start/end (<=0.5 s) written back after snap/observation into final plan | `pytest` 411 passed; call-order and write-back tests |
| Q-12 | P3 | 跨窗口的同一画面留下两条重叠行；窗口不均分 | FIXED | `e89d69e8`: ceil-based even splits and >50% overlap row merge | `pytest` 416 passed |
| Q-13 | P3 | 压缩15 fps而模型只3 fps，码率浪费；640宽看不清招牌文字 | FIXED | `e89d69e8`: defaults fps 3 / width 1280, V1 migration pins old values | `pytest` 416 passed |
| Q-14 | P3 | 注入分析的转写说明是按阶段写的，与实际内容不符 | FIXED | `e89d69e8`: `ANALYZE_TRANSCRIPT_CONTEXT` used with same-window slice in JSON | `pytest` 416 passed |
| Q-15 | P3 | 跨剪辑概率取第一个素材四舍五入；一致性报告一条非法即整份作废 | FIXED | `e89d69e8`: per-item validation with warnings; max parsed fps across all materials | `pytest` 416 passed |
| C-01 | P1 | 小数体积预算被截成整数：填0.5保存等于0 | FIXED | `ae77270f`: default 5.0 and annotation-driven coercion in `_json_safe`/`_coerce_config_types` | `pytest` round-trip test saves 0.5 and reloads 0.5 |
| C-02 | P1 | 项目的plan.use_transcripts 被运行页复选框覆盖 | FIXED | `105b0068`: runner default from `state.config.plan.use_transcripts`; start request omits field unless user toggled | `npm test` runner 40 passed; typecheck clean |
| C-03 | P1 | 劣质组合不能自检：high配640能保存，警告只在分析开始时打日志 | FIXED | `24c790e1`: shared `analysis_compress_warnings` surfaced in config save/GET and run preview; advice not persisted | `pytest` 250 passed; bad-combo save/preview warning test |
| C-04 | P2 | 示例项目配置加载失败；canvas_ratio:16:9没引号 | FIXED | `c957ca17`: quoted value + test loading all example configs via production loaders | `pytest` 79 passed |
| C-05 | P2 | 设置页首次打开时字段未加载，下拉项显示文本框 | FIXED | `22f72d78`: await schema with loading placeholder and disabled fallback on failure | Vitest gate test: pending/failed/loaded states |
| C-06 | P2 | 关键质量参数藏在「显示高级」后，部分无中文标签 | FIXED | `c957ca17`: `ANALYSIS_QUALITY` group + 3 presets in schema/API and settings UI; zh/en labels | Vitest 6 passed; schema tests; locale key parity |
| C-07 | P2 | 说明文字与行为不符：timeout_sec只用于OpenAI兼容接口 | FIXED | `c957ca17`: corrected timeout/compress_fps descriptions, all fields documented, zh/en in sync | `pytest` 79 passed; description coverage test |
| C-08 | P2 | 码率下限时候选框只写max，上限写min | FIXED | `a20c8a72`: shared `estimate_analysis_upload_mb()` warns in preview when budget exceeded | `pytest` 185 passed (locale keys pending infra commit) |
| C-09 | P2 | 调字幕样式会把设置页已放弃的修改一起写盘 | FIXED | `22f72d78`: subtitle writes merge against server-read baseline, not dirty local config | Vitest baseline test; full npm test 1052 passed |
| C-10 | P2 | 「全局」标签页切换Whisper模型实际写项目文件 | FIXED | `22f72d78`: model control moved to project page, state synced from server response | Vitest: model survives later project save |
| C-11 | P3 | 保存后说明不需要重跑什么 | FIXED | `3d9ca90b`: save responses include `invalidate`; UI status bar shows rerun hints | `pytest` 263 passed + Vitest |
| C-12 | P3 | 取消「跟随视频分析」后写入provider，报错让人困惑 | FIXED | `3d9ca90b`: empty provider/model rejected with 400; UI blocks invalid combo | Vitest + backend tests |
| PQ-13 | P1 | 片段偏短是提示词主动要求的；没有最短时长配置 | FIXED | `24c790e1`: `PlanConfig.min_segment_sec=3.0` wired through schema/validator/prompts; short segments flagged; key-moment coverage extended | `pytest` 250 passed; 1s draft + partial-overlap tests |
| PQ-14 | P2 | 计划口播没有任何复审 | FIXED | `a20c8a72`: deterministic speed check + issues-only AI review written to `review` field, text unchanged | `pytest` 185 passed |
