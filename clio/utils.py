from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import subprocess
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from pathlib import Path
from typing import Any, TypeVar

from clio._constants import VIDEO_EXTENSIONS
from clio.i18n import t
from clio.shutdown import register_process, unregister_process

T = TypeVar("T")
R = TypeVar("R")
JsonValue = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
MAX_EXTRACT_JSON_SCAN_CHARS = 2_000_000
# A 600-video project issues several probes per file (compression, analysis and
# scope discovery). Keep at least 4x a typical project's video count so a single
# preview never thrashes the cache and re-probes the same media.
_PROBE_INFO_CACHE_MAX = 12_000
_PROBE_INFO_CACHE_LOCK = threading.Lock()
_PROBE_INFO_CACHE: dict[tuple[str, str, int, int], dict[str, float]] = {}
_MEDIA_DETAILS_CACHE_MAX = 512
_MEDIA_DETAILS_CACHE_LOCK = threading.Lock()
_MEDIA_DETAILS_CACHE: dict[tuple[str, str, int, int], dict[str, Any]] = {}
# Weak values let per-path locks disappear once no caller holds them (O-17).
_PATH_WRITE_LOCKS: weakref.WeakValueDictionary[str, threading.RLock] = weakref.WeakValueDictionary()
_PATH_WRITE_LOCKS_GUARD = threading.Lock()
_BINARY_PATH_CACHE: dict[str, str] = {}
_BINARY_PATH_CACHE_LOCK = threading.Lock()


def parallel_map(func: Callable[[T], R], items: Sequence[T], *, max_workers: int = 8) -> list[R]:
    """Map *func* over *items* with bounded threads, preserving order.

    Per-file ffprobe spawns dominate scan/preview loops against network
    shares; a small pool cuts wall time while keeping per-item semantics,
    including exceptions (re-raised in input order by ``pool.map``).
    """
    if not items:
        return []
    workers = max(1, min(max_workers, len(items)))
    if workers == 1:
        return [func(item) for item in items]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(func, items))


def path_write_lock(path: Path) -> threading.RLock:
    """Return the process-wide lock that serializes writes to *path*."""
    target = Path(path)
    try:
        key = str(target.resolve())
    except OSError:
        key = str(target.absolute())
    with _PATH_WRITE_LOCKS_GUARD:
        lock = _PATH_WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_WRITE_LOCKS[key] = lock
        return lock


# ---- loopback HTTP safety ----


@contextmanager
def bypass_http_proxy() -> Iterator[None]:
    """Bypass ``HTTP_PROXY``/``HTTPS_PROXY`` for the enclosed loopback request.

    Desktop launches send a per-launch token to their own local UI server.  A
    system proxy must never see that token in its access log, so the legacy
    ``no_proxy`` and ``NO_PROXY`` variables are overridden for the duration of
    the block and restored afterwards.  Every call site targets a loopback
    address only, hence the ``*`` wildcard covers all host spellings.
    """
    keys = ("no_proxy", "NO_PROXY")
    previous = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ[key] = "localhost,127.0.0.1,::1,[::1],*"
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ---- subprocess wrappers for cross-platform encoding safety ----
# On Chinese Windows text=True defaults to GBK, which crashes on UTF-8
# filenames in ffmpeg stderr.  These wrappers force utf-8 + errors=replace.


def no_console_kwargs() -> dict:
    """Windows kwargs to avoid a visible console window per subprocess.

    GUI hosts (desktop UI) have no console; without CREATE_NO_WINDOW every
    ffmpeg/ffprobe/pip child flashes a black console window. No-op elsewhere.
    """
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def run_subprocess(
    cmd: list[str],
    **kwargs,
) -> subprocess.CompletedProcess:
    """subprocess.run() wrapper — forces UTF-8 encoding in text mode."""
    in_text = kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding")
    if in_text:
        kwargs.setdefault("encoding", "utf-8")
        kwargs.setdefault("errors", "replace")
    if not kwargs.get("creationflags"):
        kwargs.update(no_console_kwargs())
    return subprocess.run(cmd, **kwargs)


def popen_subprocess(
    cmd: list[str],
    **kwargs,
) -> subprocess.Popen:
    """subprocess.Popen() wrapper — forces UTF-8 encoding in text mode."""
    if kwargs.get("text") or kwargs.get("universal_newlines"):
        kwargs.setdefault("encoding", "utf-8")
        kwargs.setdefault("errors", "replace")
    if not kwargs.get("creationflags"):
        kwargs.update(no_console_kwargs())
    return subprocess.Popen(cmd, **kwargs)


def parse_retry_after(raw: str | None, *, now: Callable[[], float] | None = None) -> float | None:
    """把 Retry-After 头解析为非负秒数；无法解析时返回 None。

    支持 delta-seconds 与 HTTP-date 两种形式。HTTP-date 以当前时间（或 now()）
    为基准换算成剩余秒数，已过期则归零。
    """
    if not raw:
        return None
    raw = raw.strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)  # noqa: UP017
        seconds = retry_at.timestamp() - (now() if now is not None else time.time())
    if not isfinite(seconds):
        return None
    return max(0.0, seconds)


def retry_after_seconds(exc: BaseException) -> float | None:
    """从携带 HTTP 响应的异常里读取 Retry-After；没有就返回 None。"""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except (AttributeError, TypeError, ValueError):
        return None
    return parse_retry_after(raw)


def with_retry(
    fn: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float | None = None,
    retry_on: tuple[type[BaseException], ...] = (),
    what: str = "operation",
    should_retry: Callable[[BaseException], bool] | None = None,
    delay_for: Callable[[BaseException], float | None] | None = None,
    jitter: float = 0.25,
    cancel_event: threading.Event | None = None,
    sleep: Callable[[float], None] | None = None,
) -> T:
    """调用 fn()，按指数退避（1s/2s/4s）重试最多 attempts 次。

    只对 retry_on 列出的异常类型重试；其它异常（如 ValueError）立即抛出。
    如果提供了 should_retry 函数，在异常类型匹配后额外调用该函数判断是否应重试。
    delay_for 可返回该异常指定的等待秒数（如 429 的 Retry-After），优先于指数退避。
    指数退避默认叠加 ±25% 抖动，避免多个任务同时重试。
    提供 cancel_event 时，重试等待期间被取消会立刻抛出 InterruptedError。

    用法::

        return with_retry(
            lambda: self._client.post(...).json()["choices"][0]["message"]["content"],
            attempts=3, retry_on=(httpx.HTTPError,),
            what="OpenAI 兼容 API",
        )
    """
    sleep_fn = sleep if sleep is not None else time.sleep

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError(t("utils.retry.cancelled", {"what": what}))

    def wait(seconds: float) -> None:
        if cancel_event is None:
            sleep_fn(seconds)
        elif cancel_event.wait(seconds):
            raise InterruptedError(t("utils.retry.cancelled", {"what": what}))

    last_exc: BaseException | None = None
    for i in range(attempts):
        check_cancelled()
        try:
            return fn()
        except BaseException as e:
            if not isinstance(e, retry_on):
                raise
            if should_retry is not None and not should_retry(e):
                raise
            last_exc = e
            check_cancelled()
            if i + 1 >= attempts:
                print(
                    t(
                        "utils.retry.give_up",
                        {"what": what, "attempts": attempts, "error": f"{type(e).__name__}: {e}"},
                    )
                )
                break
            delay: float | None = None
            if delay_for is not None:
                try:
                    delay = delay_for(e)
                except Exception:  # noqa: BLE001 - optional delay hook is best-effort
                    delay = None
            if delay is None:
                delay = base_delay * (2**i)
                if jitter > 0:
                    delay *= 1.0 + random.uniform(-jitter, jitter)
            if max_delay is not None:
                delay = min(delay, max_delay)
            delay = max(0.0, delay)
            print(
                t(
                    "utils.retry.retrying",
                    {
                        "what": what,
                        "error": f"{type(e).__name__}: {str(e)[:80]}",
                        "delay": f"{delay:.1f}",
                        "attempt": i + 2,
                        "attempts": attempts,
                    },
                )
            )
            wait(delay)
    assert last_exc is not None
    raise last_exc


def _fix_trailing_commas(text: str) -> str:
    """移除 JSON 中数组/对象末尾多余的逗号，使 json.loads 能解析。"""
    return re.sub(r",\s*([}\]])", r"\1", text)


def _repair_truncated_json(text: str) -> str | None:
    """Best-effort close of truncated JSON objects/arrays.

    Models often hit max_tokens mid-string; the partial payload still has the
    leading structure. Close any open string, drop a dangling comma, then close
    open braces/brackets so json.loads can recover partial results.
    """
    if not text or "{" not in text:
        return None
    # Start from first object brace (ignore prose prefix)
    start = text.find("{")
    s = text[start:].rstrip()
    if not s:
        return None

    stack: list[str] = []
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch == "}" and stack and stack[-1] == "{" or ch == "]" and stack and stack[-1] == "[":
            stack.pop()

    if not stack and not in_str:
        return None  # structurally closed already; not a truncation case

    repaired = s
    if in_str:
        repaired += '"'
    # Drop trailing comma before we close containers
    repaired = re.sub(r",\s*$", "", repaired)
    while stack:
        opener = stack.pop()
        repaired += "]" if opener == "[" else "}"
    return repaired


def _try_load_json_object(candidate: str) -> dict | None:
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def extract_json(text: str) -> dict:
    """从 AI 返回的文本中容错提取 JSON 对象。

    顺序：整段解析 → 贪婪 {...} 块 → 清尾逗号 → 截断补全（关字符串/括号）。
    都失败时抛出 ValueError，含原文前 500 字方便排查。
    """
    text = text.strip()
    loaded = _try_load_json_object(text)
    if loaded is not None:
        return loaded

    if len(text) > MAX_EXTRACT_JSON_SCAN_CHARS:
        raise ValueError(
            t(
                "utils.json.too_long",
                {"actual": len(text), "limit": MAX_EXTRACT_JSON_SCAN_CHARS},
            )
        )

    match = re.search(r"\{[\s\S]*\}", text)
    candidates: list[str] = []
    if match:
        candidates.append(match.group())
    # Also try from first `{` to end (truncated payloads often have no final `}`)
    first_brace = text.find("{")
    if first_brace >= 0:
        tail = text[first_brace:]
        if tail not in candidates:
            candidates.append(tail)

    last_err: Exception | None = None
    for candidate in candidates:
        loaded = _try_load_json_object(candidate)
        if loaded is not None:
            return loaded
        fixed = _fix_trailing_commas(candidate)
        loaded = _try_load_json_object(fixed)
        if loaded is not None:
            return loaded
        repaired = _repair_truncated_json(fixed)
        if repaired:
            loaded = _try_load_json_object(repaired)
            if loaded is not None:
                print(t("utils.json.repaired"))
                return loaded
        try:
            json.loads(candidate)
        except json.JSONDecodeError as e:
            last_err = e

    hint = f" ({last_err})" if last_err else ""
    raise ValueError(t("utils.json.parse_failed", {"hint": hint, "preview": text[:500]}))


def mask_if_looks_like_key(value: str) -> str:
    """如果字符串看起来像 API key 而非环境变量名，遮蔽中间部分。

    避免错误信息把误填的 key 原样回显到终端/日志。
    """
    if not value:
        return value
    if value.startswith(("sk-", "sk_", "AIza", "gho_", "ghp_", "xai-")) and len(value) > 12:
        return f"{value[:4]}***{value[-4:]}"
    if len(value) > 32 and " " not in value:
        return f"{value[:6]}***{value[-4:]}"
    return value


def _ffmpeg_search_roots() -> list[Path]:
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    user_home = Path(os.environ.get("USERPROFILE", ""))
    search_roots = [
        local_app / "Microsoft/WinGet/Packages",
        Path("C:/ProgramData/chocolatey/lib/ffmpeg/tools/ffmpeg/bin"),
        user_home / "scoop/apps/ffmpeg/current/bin",
        Path("C:/Program Files/ffmpeg/bin"),
        Path("C:/Tools/ffmpeg/bin"),
    ]
    ffmpeg_home = os.environ.get("FFMPEG_HOME")
    if ffmpeg_home:
        search_roots.append(Path(ffmpeg_home))
    return search_roots


def _ffmpeg_glob_patterns(name: str) -> tuple[str, ...]:
    """Depth-bounded layouts used by WinGet, Chocolatey, Scoop, and manual installs.

    An unbounded ``**`` walk through a package cache costs tens of thousands of
    stat calls, which is painful because this lookup runs once per media file
    in planning and preview paths. Probe the known layouts instead.
    """
    suffixes = (".exe", "") if os.name == "nt" else ("",)
    patterns: list[str] = []
    for suffix in suffixes:
        binary = f"{name}{suffix}"
        patterns.append(binary)
        for depth in (1, 2, 3, 4):
            patterns.append("/".join(["*"] * depth + ["bin", binary]))
    return tuple(patterns)


def discover_ffmpeg_bin(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found

    try:
        from clio.ffmpeg_install import managed_binary

        managed = managed_binary(name)
        if managed.is_file():
            return str(managed)
    except Exception:  # noqa: BLE001 - managed lookup must not break legacy discovery
        pass

    for search_root in _ffmpeg_search_roots():
        if not search_root.is_dir():
            continue
        for pattern in _ffmpeg_glob_patterns(name):
            matches = sorted(search_root.glob(pattern))
            if matches:
                return str(matches[0])
    return None


def clear_binary_cache() -> None:
    """Forget memoized binary lookups (call after installing ffmpeg)."""
    with _BINARY_PATH_CACHE_LOCK:
        _BINARY_PATH_CACHE.clear()


def _discover_ffmpeg_bin_cached(name: str) -> str | None:
    """Memoized :func:`discover_ffmpeg_bin` for per-file call sites.

    Only successful lookups are cached, so installing ffmpeg at runtime is
    still picked up by the next call, and a vanished binary is re-discovered.
    """
    with _BINARY_PATH_CACHE_LOCK:
        cached = _BINARY_PATH_CACHE.get(name)
    if cached is not None:
        try:
            if Path(cached).is_file():
                return cached
        except OSError:
            pass
        with _BINARY_PATH_CACHE_LOCK:
            _BINARY_PATH_CACHE.pop(name, None)
    found = discover_ffmpeg_bin(name)
    if found:
        with _BINARY_PATH_CACHE_LOCK:
            _BINARY_PATH_CACHE[name] = found
    return found


def resolve_binary(configured: str, fallback: str) -> str:
    if configured:
        path = Path(configured)
        if path.is_file():
            return str(path)
        raise FileNotFoundError(t("utils.binary.configured_missing", {"path": configured}))

    found = _discover_ffmpeg_bin_cached(fallback)
    if found:
        return found
    setup_script = "setup.ps1" if os.name == "nt" else "setup.sh"
    raise FileNotFoundError(t("utils.binary.missing_setup", {"binary": fallback, "setup": setup_script}))


def probe_ffmpeg_deps(
    ffmpeg_configured: str = "",
    ffprobe_configured: str = "",
) -> dict:
    """Report ffmpeg/ffprobe availability without raising.

    Returns:
        ok: True only if both resolve.
        ffmpeg / ffprobe: resolved path or None.
        missing: list of missing tool names.
        detail: Chinese message for UI (empty when ok).
    """
    result = preflight_media_deps(
        ffmpeg_configured,
        ffprobe_configured,
        required=("ffmpeg", "ffprobe"),
    )
    missing = result["missing"]
    if isinstance(missing, list) and missing:
        setup = "setup.ps1" if os.name == "nt" else "setup.sh"
        labels = t("common.list_separator").join(str(name) for name in missing)
        result["detail"] = t("utils.media.missing_detail_compact", {"labels": labels, "setup": setup})
    return {key: result[key] for key in ("ok", "ffmpeg", "ffprobe", "missing", "detail")}


_MEDIA_DEPENDENCIES_BY_STEP: dict[str, tuple[str, ...]] = {
    "compress": ("ffmpeg", "ffprobe"),
    "label": ("ffmpeg",),
    "transcribe": ("ffmpeg", "ffprobe"),
}
_ALL_PIPELINE_STEPS = (
    "compress",
    "transcribe",
    "analyze",
    "consistency",
    "voiceover",
    "plan",
    "plan_voiceover",
    "label",
)


def media_dependencies_for_steps(steps: Iterable[str] | None) -> tuple[str, ...]:
    """Return the required media binaries for a pipeline step selection.

    An empty selection has the same meaning as the pipeline's default (all
    steps), so it includes every dependency used by the default pipeline.
    Unknown steps are ignored here and remain subject to pipeline validation.
    """
    selected = tuple(steps) if steps else _ALL_PIPELINE_STEPS
    required: list[str] = []
    for step in selected:
        for binary in _MEDIA_DEPENDENCIES_BY_STEP.get(step, ()):
            if binary not in required:
                required.append(binary)
    return tuple(required)


def preflight_media_deps(
    ffmpeg_configured: str = "",
    ffprobe_configured: str = "",
    *,
    required: Iterable[str] = ("ffmpeg", "ffprobe"),
) -> dict[str, object]:
    """Resolve only the media binaries required by the pending operation.

    This is intentionally side-effect free: it only resolves configured paths
    or discovery locations and never creates tasks, directories, or files.
    """
    requested = set(required)
    required_names = tuple(name for name in ("ffmpeg", "ffprobe") if name in requested)
    configured = {
        "ffmpeg": ffmpeg_configured if isinstance(ffmpeg_configured, str) else "",
        "ffprobe": ffprobe_configured if isinstance(ffprobe_configured, str) else "",
    }
    found: dict[str, str | None] = {"ffmpeg": None, "ffprobe": None}
    missing: list[str] = []
    for name in required_names:
        try:
            found[name] = resolve_binary(configured[name], name)
        except FileNotFoundError:
            missing.append(name)

    setup = "setup.ps1" if os.name == "nt" else "setup.sh"
    detail = ""
    if missing:
        labels = t("common.list_separator").join(missing)
        detail = t("utils.media.missing_detail", {"labels": labels, "setup": setup})
    return {
        "ok": not missing,
        "required": list(required_names),
        "ffmpeg": found["ffmpeg"],
        "ffprobe": found["ffprobe"],
        "missing": missing,
        "detail": detail,
    }


def preflight_config_media_deps(config: object, *, required: Iterable[str]) -> dict[str, object]:
    """Run :func:`preflight_media_deps` against an AppConfig-like object."""
    paths = getattr(config, "paths", None)
    return preflight_media_deps(
        getattr(paths, "ffmpeg", ""),
        getattr(paths, "ffprobe", ""),
        required=required,
    )


def media_dependency_error(preflight: dict[str, object]) -> dict[str, object]:
    """Build the stable HTTP error payload for a failed media preflight."""
    detail = str(preflight.get("detail") or t("utils.media.unavailable"))
    return {
        "ok": False,
        "code": "media_dependency_missing",
        "error": detail,
        "preflight": preflight,
    }


def find_videos(directory: Path, recursive: bool = False) -> list[Path]:
    if not directory.is_dir():
        raise NotADirectoryError(t("utils.directory.missing", {"path": directory}))
    if recursive:
        files = [p for p in sorted(directory.rglob("*")) if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS]
    else:
        files = [p for p in sorted(directory.iterdir()) if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS]
    return files


def _probe_cache_key(video_path: Path, ffprobe: str) -> tuple[str, str, int, int] | None:
    try:
        st = video_path.stat()
    except OSError:
        return None
    return (ffprobe, str(video_path.resolve()), st.st_size, st.st_mtime_ns)


def _get_cached_probe_info(key: tuple[str, str, int, int] | None) -> dict[str, float] | None:
    if key is None:
        return None
    with _PROBE_INFO_CACHE_LOCK:
        cached = _PROBE_INFO_CACHE.get(key)
        return dict(cached) if cached is not None else None


def _set_cached_probe_info(key: tuple[str, str, int, int] | None, info: dict[str, float]) -> None:
    if key is None:
        return
    with _PROBE_INFO_CACHE_LOCK:
        if len(_PROBE_INFO_CACHE) >= _PROBE_INFO_CACHE_MAX and key not in _PROBE_INFO_CACHE:
            _PROBE_INFO_CACHE.pop(next(iter(_PROBE_INFO_CACHE)))
        _PROBE_INFO_CACHE[key] = dict(info)


_DEFAULT_PROBE_TIMEOUT = 30.0


def run_probe(
    cmd: list[str],
    *,
    timeout: float = _DEFAULT_PROBE_TIMEOUT,
    cancel_event: threading.Event | None = None,
    max_output_bytes: int = 4096,
) -> subprocess.CompletedProcess:
    """Run ffprobe with timeout, cancel signal, and a streaming output cap.

    Output is read incrementally and the process is terminated as soon as the
    cumulative byte budget is exceeded (O-22). Cancellation is polled while the
    process runs instead of being checked only once before it starts.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("probe cancelled")
    proc = popen_subprocess(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    register_process(proc)
    cap = max(0, int(max_output_bytes))
    total = 0
    cap_lock = threading.Lock()
    overflow = threading.Event()
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []

    def drain(stream, sink: list[str]) -> None:
        nonlocal total
        try:
            while not overflow.is_set():
                chunk = stream.read(4096)
                if not chunk:
                    break
                with cap_lock:
                    room = cap - total
                    if room <= 0:
                        overflow.set()
                        break
                    sink.append(chunk[:room])
                    total += len(chunk[:room])
                    if total >= cap:
                        overflow.set()
                if overflow.is_set():
                    with suppress(Exception):
                        proc.terminate()
                    break
        except (OSError, ValueError):
            pass
        finally:
            with suppress(Exception):
                stream.close()

    readers = [
        threading.Thread(target=drain, args=(proc.stdout, stdout_parts), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, stderr_parts), daemon=True),
    ]
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        for reader in readers:
            reader.start()
        while any(reader.is_alive() for reader in readers):
            if cancel_event is not None and cancel_event.is_set():
                with suppress(Exception):
                    proc.terminate()
                raise InterruptedError("probe cancelled")
            if time.monotonic() > deadline:
                with suppress(Exception):
                    proc.kill()
                raise TimeoutError(f"probe timed out after {timeout}s: {' '.join(cmd)}")
            time.sleep(0.01)
        # Readers finish at EOF; reap the child before inspecting its status.
        try:
            proc.wait(timeout=max(1.0, float(timeout)))
        except subprocess.TimeoutExpired:
            with suppress(Exception):
                proc.kill()
            proc.wait(timeout=1.0)
        returncode = 0 if overflow.is_set() else proc.returncode
        result = subprocess.CompletedProcess(cmd, returncode, "".join(stdout_parts), "".join(stderr_parts))
        if returncode != 0:
            result.check_returncode()
        return result
    finally:
        if proc.poll() is None:
            with suppress(Exception):
                proc.kill()
            with suppress(Exception):
                proc.wait(timeout=1.0)
        for reader in readers:
            reader.join(timeout=0.5)
        unregister_process(proc)


def get_duration_sec(video_path: Path, ffprobe: str) -> float:
    key = _probe_cache_key(video_path, ffprobe)
    cached = _get_cached_probe_info(key)
    if cached is not None and "duration_sec" in cached:
        return cached["duration_sec"]
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    result = run_probe(cmd)
    raw = result.stdout.strip()
    if raw in ("N/A", "inf", "-inf", ""):
        raise ValueError(t("utils.ffprobe.invalid_duration", {"duration": raw, "path": video_path}))
    duration = float(raw)
    if key is not None:
        size_mb = key[2] / (1024 * 1024)
        _set_cached_probe_info(key, {"duration_sec": duration, "size_mb": size_mb})
    return duration


def _exclusive_random_tmp(path: Path) -> tuple[Path, int]:
    """Return a random temp path in *path*'s directory opened exclusively.

    Opening with O_CREAT|O_EXCL fails if anything (including a planted
    symlink) already occupies the random name, so writes never follow or
    overwrite pre-placed links.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(32):
        tmp = path.parent / f".{path.name}.{os.urandom(8).hex()}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        return tmp, fd
    raise OSError(t("utils.temp.unique_failed", {"path": path}))


def write_text_atomic(path: Path, text: str) -> None:
    """Write text via a random exclusive temp file then atomically replace."""
    write_bytes_atomic(path, text.encode("utf-8"))


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Write bytes via exclusive temp → fsync → atomic replace → parent fsync.

    Preserves the previous file mode when replacing an existing path (POSIX).
    Best-effort cleanup of stale ``.<name>.*.tmp`` siblings older than 24h.
    """
    path = Path(path)
    with path_write_lock(path):
        _write_bytes_atomic_unlocked(path, data)


def _write_bytes_atomic_unlocked(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _throttled_cleanup_stale_atomic_tmps(path)
    existing_mode: int | None = None
    if path.exists():
        try:
            existing_mode = path.stat().st_mode & 0o777
        except OSError:
            existing_mode = None
    tmp, fd = _exclusive_random_tmp(path)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if existing_mode is not None:
            with suppress(OSError):
                os.chmod(tmp, existing_mode)
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


_STALE_TMP_MAX_AGE_SEC = 24 * 3600
# Scanning a directory for abandoned temps on every atomic save is expensive
# during bulk writes. At most one scan per directory every 60 s is enough for
# 24h-old leftovers (O-11).
_ATOMIC_TMP_CLEANUP_INTERVAL_SEC = 60.0
_atomic_tmp_cleanup_lock = threading.Lock()
_last_atomic_tmp_cleanup: dict[str, float] = {}


def _throttled_cleanup_stale_atomic_tmps(path: Path) -> None:
    """Run the stale-temp scan at most once per directory per 60 seconds."""
    try:
        key = str(path.parent.resolve())
    except OSError:
        key = str(path.parent)
    now = time.monotonic()
    with _atomic_tmp_cleanup_lock:
        last = _last_atomic_tmp_cleanup.get(key)
        if last is not None and now - last < _ATOMIC_TMP_CLEANUP_INTERVAL_SEC:
            return
        _last_atomic_tmp_cleanup[key] = now
    _cleanup_stale_atomic_tmps(path)


def _cleanup_stale_atomic_tmps(path: Path, *, max_age_sec: float = _STALE_TMP_MAX_AGE_SEC) -> None:
    """Remove abandoned exclusive temp siblings left by crashed writers."""
    parent = path.parent
    if not parent.is_dir():
        return
    prefix = f".{path.name}."
    now = time.time()
    try:
        entries = list(parent.iterdir())
    except OSError:
        return
    for p in entries:
        name = p.name
        if not (name.startswith(prefix) and name.endswith(".tmp")):
            continue
        try:
            age = now - p.stat().st_mtime
        except OSError:
            continue
        if age < max_age_sec:
            continue
        with suppress(OSError):
            p.unlink(missing_ok=True)


def _fsync_dir(dir_path: Path) -> None:
    """Best-effort fsync of a directory so rename durability sticks on crash."""
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        with suppress(OSError):
            os.fsync(fd)
    finally:
        with suppress(OSError):
            os.close(fd)


def _secret_has_insecure_perms(path: Path) -> bool:
    """True when *path* exists and grants group/other access (POSIX only).

    Windows has no POSIX mode bits; ACL hardening there is best-effort via
    icacls during write, so existing copies are not flagged.
    """
    if os.name == "nt":
        return False
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        return False
    return bool(mode & 0o077)


def _restrict_secret_to_owner(path: Path) -> None:
    """Best-effort: make *path* readable/writable only by the current user."""
    if os.name != "nt":
        with suppress(OSError):
            os.chmod(path, 0o600)
        return
    user = os.environ.get("USERNAME") or os.environ.get("USER")
    if not user:
        return
    with suppress(OSError, subprocess.SubprocessError):
        run_subprocess(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True,
            timeout=15,
        )


def write_secret_atomic(path: Path, text: str) -> None:
    """Atomically write a secrets file (e.g. .env) restricted to the current user.

    The temp file is created with 0o600 and atomically renamed into place, then
    permissions are re-asserted (POSIX chmod 0o600 / Windows icacls). If *path*
    already exists with group/other access, refuse to overwrite so a tampered or
    exposed copy is never silently replaced with fresh secrets.
    """
    if _secret_has_insecure_perms(path):
        raise PermissionError(t("utils.secret.insecure", {"path": path}))
    tmp, fd = _exclusive_random_tmp(path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    _restrict_secret_to_owner(path)


def write_json_atomic(path: Path, data: JsonValue, *, ensure_ascii: bool = False, indent: int = 2) -> None:
    """Write JSON via a random exclusive temp file then atomically replace."""
    body = json.dumps(data, ensure_ascii=ensure_ascii, indent=indent)
    write_text_atomic(path, body)


def sanitize_name(text: str, max_len: int = 40) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", text)
    text = re.sub(r"\s+", "_", text.strip())
    return text[:max_len] or "clip"


def safe_basename(text: str, max_len: int = 40) -> str:
    """Sanitize *text* into a single, traversal-free basename.

    Like sanitize_name but additionally rejects absolute/`..` segments so the
    result can never escape a parent directory when joined into a path.
    """
    name = sanitize_name(text, max_len=max_len)
    if not name or name in {".", ".."}:
        raise ValueError(t("utils.name.invalid", {"name": repr(text)}))
    if ".." in name.split("_"):
        raise ValueError(t("utils.name.invalid", {"name": repr(text)}))
    return name


def plan_day_stem(day_label: str) -> str:
    """Return the sanitized stem shared by every plan writer and reader."""
    return safe_basename(day_label, max_len=60)


def format_index(index: int, width: int) -> str:
    return str(index).zfill(width)


def validate_within_root(path: Path, root: Path) -> Path:
    """Resolve *path* and verify it is within *root* (no symlink escape).

    Rejects when *root* itself is a symlink, when any path component under
    *root* is a symlink (even if the final target stays inside the root), or
    when the resolved path escapes *root*.

    Returns the resolved path on success.
    Raises ValueError if the path escapes root or involves a symlink.
    """
    abs_root = root.absolute()
    try:
        if abs_root.is_symlink():
            raise ValueError(f"symlink not allowed: {root}")
    except ValueError:
        raise
    except OSError:
        pass

    root_resolved = abs_root.resolve()
    abs_path = path.absolute()

    # Walk lexical components under root without following links so an
    # intermediate symlink cannot be laundered by Path.resolve().
    try:
        rel = abs_path.relative_to(abs_root)
    except ValueError:
        rel = None
    if rel is not None:
        cur = abs_root
        for part in rel.parts:
            cur = cur / part
            try:
                if cur.is_symlink():
                    raise ValueError(f"symlink not allowed: {cur}")
            except ValueError:
                raise
            except OSError:
                pass

    resolved = path.resolve()
    try:
        if not resolved.is_relative_to(root_resolved):
            raise ValueError(f"path escapes root: {path} not within {root}")
    except TypeError:
        raise ValueError(f"path escapes root: {path} not within {root}") from None
    try:
        if resolved.is_symlink():
            raise ValueError(f"symlink not allowed: {path}")
    except ValueError:
        raise
    except OSError:
        pass
    return resolved


def probe_video_info(video_path: Path, ffprobe: str) -> dict:
    key = _probe_cache_key(video_path, ffprobe)
    cached = _get_cached_probe_info(key)
    if cached is not None and "duration_sec" in cached and "size_mb" in cached:
        return {"duration_sec": round(cached["duration_sec"], 2), "size_mb": round(cached["size_mb"], 2)}
    duration = get_duration_sec(video_path, ffprobe)
    size_mb = video_path.stat().st_size / (1024 * 1024)
    _set_cached_probe_info(key, {"duration_sec": duration, "size_mb": size_mb})
    return {"duration_sec": round(duration, 2), "size_mb": round(size_mb, 2)}


def _ratio_to_float(raw: Any) -> float | None:
    """Parse ffprobe numeric output (plain decimal or ``num/den`` fraction)."""
    if raw is None:
        return None
    text = str(raw).strip()
    if text in ("", "N/A", "0/0", "inf", "-inf"):
        return None
    try:
        if "/" in text:
            num, _, den = text.partition("/")
            den_value = float(den)
            return float(num) / den_value if den_value else None
        return float(text)
    except (TypeError, ValueError):
        return None


def _positive_int(raw: Any) -> int | None:
    value = _ratio_to_float(raw)
    if value is None or value <= 0:
        return None
    return int(value)


def probe_media_details(video_path: Path, ffprobe: str) -> dict[str, Any]:
    """Probe container/stream details for the video info panel.

    Cached by (ffprobe, resolved path, size, mtime) so repeated hovers never
    re-run ffprobe. Raises on probe failure; callers degrade to stat-only info.
    """
    key = _probe_cache_key(video_path, ffprobe)
    if key is not None:
        with _MEDIA_DETAILS_CACHE_LOCK:
            cached = _MEDIA_DETAILS_CACHE.get(key)
            if cached is not None:
                return dict(cached)
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        (
            "format=duration,size,bit_rate,format_name:"
            "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,bit_rate,"
            "pix_fmt,color_transfer,color_primaries,color_space"
        ),
        "-of",
        "json",
        str(video_path),
    ]
    result = run_probe(cmd, max_output_bytes=65536)
    data = json.loads(result.stdout or "{}")
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video_stream: dict[str, Any] = next((s for s in streams if s.get("codec_type") == "video"), {})
    fps = _ratio_to_float(video_stream.get("avg_frame_rate"))
    if fps is None:
        fps = _ratio_to_float(video_stream.get("r_frame_rate"))
    details: dict[str, Any] = {
        "duration_sec": _ratio_to_float(fmt.get("duration")),
        "size_bytes": _positive_int(fmt.get("size")),
        "bit_rate_bps": _positive_int(video_stream.get("bit_rate")) or _positive_int(fmt.get("bit_rate")),
        "format_name": str(fmt.get("format_name") or ""),
        "width": _positive_int(video_stream.get("width")),
        "height": _positive_int(video_stream.get("height")),
        "fps": round(fps, 3) if fps else None,
        "codec": str(video_stream.get("codec_name") or ""),
        "pix_fmt": str(video_stream.get("pix_fmt") or ""),
        "color_transfer": str(video_stream.get("color_transfer") or ""),
        "color_primaries": str(video_stream.get("color_primaries") or ""),
        "color_space": str(video_stream.get("color_space") or ""),
    }
    if key is not None:
        with _MEDIA_DETAILS_CACHE_LOCK:
            if len(_MEDIA_DETAILS_CACHE) >= _MEDIA_DETAILS_CACHE_MAX and key not in _MEDIA_DETAILS_CACHE:
                _MEDIA_DETAILS_CACHE.pop(next(iter(_MEDIA_DETAILS_CACHE)))
            _MEDIA_DETAILS_CACHE[key] = dict(details)
    return details


_MAX_STDERR_TAIL = 200
_STDERR_DRAIN_TIMEOUT_SEC = 5.0
logger = logging.getLogger("clio.utils")


def run_ffmpeg(
    args: list[str],
    ffmpeg: str,
    progress_callback: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    cmd = [ffmpeg, *args]
    process = popen_subprocess(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, bufsize=1)
    register_process(process)
    stderr_lines: list[str] = []
    time_pat = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")
    cancel_flag = [False]
    callback_error_logged = False

    def _reader() -> None:
        nonlocal callback_error_logged
        assert process.stderr is not None
        try:
            # Drain to EOF: an early `break` would leave ffmpeg blocked on a
            # full pipe. The caller bounds this loop and closes stderr on
            # shutdown if the child never closes its end.
            for line in process.stderr:
                if "error" in line.lower() or "warning" in line.lower():
                    print(line, end="")
                if len(stderr_lines) >= _MAX_STDERR_TAIL:
                    stderr_lines.pop(0)
                stderr_lines.append(line)
                if progress_callback:
                    m = time_pat.search(line)
                    if m:
                        h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
                        try:
                            progress_callback(h * 3600 + mi * 60 + s)
                        except Exception:
                            # A broken callback must never kill the pipe reader.
                            if not callback_error_logged:
                                callback_error_logged = True
                                logger.exception("ffmpeg progress callback failed")
        except (OSError, ValueError):
            # stderr may be closed by the bounded drain below during shutdown.
            pass

    reader = threading.Thread(target=_reader, daemon=True, name="ffmpeg-stderr-reader")
    reader.start()
    try:
        while True:
            if cancel_event and cancel_event.is_set():
                cancel_flag[0] = True
                process.terminate()
                raise InterruptedError(t("utils.ffmpeg.cancelled"))
            try:
                process.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                pass
        # Keep draining after the process exits, without blocking shutdown.
        drain_deadline = time.monotonic() + _STDERR_DRAIN_TIMEOUT_SEC
        while reader.is_alive() and time.monotonic() < drain_deadline:
            if cancel_event and cancel_event.is_set():
                cancel_flag[0] = True
                process.terminate()
                raise InterruptedError(t("utils.ffmpeg.cancelled"))
            reader.join(timeout=0.2)
        if reader.is_alive() and process.stderr is not None:
            with suppress(OSError, ValueError):
                process.stderr.close()
            reader.join(timeout=1)
    except BaseException:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        raise
    finally:
        unregister_process(process)
    if not cancel_flag[0] and process.returncode != 0:
        raise RuntimeError(t("utils.ffmpeg.failed", {"command": " ".join(cmd), "stderr": "".join(stderr_lines)}))
