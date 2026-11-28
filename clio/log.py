from __future__ import annotations

import contextlib
import logging
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import TextIO

from clio import session_log
from clio.i18n import t
from clio.log_history import _valid_log_name
from clio.privacy import redact_sensitive

_LOGGER_NAME = "clio"
_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

# 单个小时日志的写入上限；超出后暂停该小时文件写入，避免无限增长拖垮磁盘。
_MAX_LOG_BYTES = 64 * 1024 * 1024
# 连续写入失败达到该次数后停用文件日志，防止每次 emit 都重复报错刷屏。
_MAX_CONSECUTIVE_FAILURES = 5
_STREAM_ERRORS = (OSError, ValueError, RuntimeError)


def _protected_stderr() -> TextIO | None:
    """受保护的原始 stderr；日志自身出错时只写这里，避免经 TeeWriter 回灌递归。"""
    return sys.__stderr__


class _HourlyFileHandler(logging.Handler):
    """按当前小时自动切文件：logs/YYYY-MM-DD-HH.log。"""

    def __init__(self, logs_dir: Path, retention_days: int = 0) -> None:
        super().__init__()
        self._logs_dir = logs_dir
        self._retention_days = max(0, int(retention_days))
        self._current_hour: str | None = None
        self._current_file: TextIO | None = None
        self._failure_count = 0
        self._failed = False
        self._quota_warned = False
        self.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATEFMT))
        self._rotate(datetime.now())

    def _rotate(self, ts: datetime) -> None:
        hour_key = ts.strftime("%Y-%m-%d-%H")
        if hour_key == self._current_hour:
            return
        if self._current_file is not None:
            with contextlib.suppress(*_STREAM_ERRORS):
                self._current_file.close()
            self._current_file = None
        self._logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._logs_dir / f"{hour_key}.log"
        try:
            self._current_file = open(log_path, "a", encoding="utf-8")  # noqa: SIM115
        except OSError as e:
            self._emergency(t("log.write_failed_disabled", {"detail": e}))
            self._failed = True
            return
        try:
            import os

            if hasattr(os, "chmod"):
                os.chmod(log_path, 0o600)
        except OSError:
            pass
        self._current_hour = hour_key
        self._failure_count = 0
        self._prune_old_files(ts)

    def _prune_old_files(self, now: datetime) -> None:
        if self._retention_days <= 0:
            return
        cutoff = now - timedelta(days=self._retention_days)
        try:
            entries = list(self._logs_dir.iterdir())
        except OSError:
            return
        for path in entries:
            if not path.is_file() or path.is_symlink():
                continue
            try:
                stamp = datetime.strptime(path.name, "%Y-%m-%d-%H.log")
            except ValueError:
                continue
            if stamp >= cutoff:
                continue
            try:
                path.unlink()
            except OSError:
                continue

    def _over_quota(self) -> bool:
        if self._current_file is None:
            return False
        try:
            return self._current_file.tell() >= _MAX_LOG_BYTES
        except _STREAM_ERRORS:
            return False

    def _emergency(self, message: str) -> None:
        stream = _protected_stderr()
        if stream is None:
            return
        try:
            stream.write(message + "\n")
            stream.flush()
        except _STREAM_ERRORS:
            pass

    def emit(self, record: logging.LogRecord) -> None:
        if self._failed:
            return
        if self._over_quota():
            if not self._quota_warned:
                self._quota_warned = True
                self._emergency(t("log.quota_paused", {"size": format_size(_MAX_LOG_BYTES)}))
            return
        try:
            self._rotate(datetime.fromtimestamp(record.created))
            if self._failed:
                return
            assert self._current_file is not None
            msg = redact_sensitive(self.format(record)) + "\n"
            self._current_file.write(msg)
            self._current_file.flush()
            self._failure_count = 0
        except _STREAM_ERRORS:
            self._failure_count += 1
            self.handleError(record)
            if self._failure_count >= _MAX_CONSECUTIVE_FAILURES:
                self._failed = True
                self._emergency(t("log.consecutive_failures", {"count": _MAX_CONSECUTIVE_FAILURES}))

    def handleError(self, record: logging.LogRecord) -> None:
        """只写受保护的原始 stderr，避免经 TeeWriter 回灌 logger 形成递归。"""
        stream = _protected_stderr()
        if stream is None:
            return
        with contextlib.suppress(*_STREAM_ERRORS):
            stream.write(t("log.write_failed_check_disk") + "\n")
            traceback.print_exc(file=stream)
            stream.flush()

    def close(self) -> None:
        if self._current_file is not None:
            with contextlib.suppress(*_STREAM_ERRORS):
                self._current_file.close()
            self._current_file = None
        super().close()


class _TeeWriter:
    """把每一次 write 同时写到原始 stream 和 logger。"""

    def __init__(self, original: TextIO, logger: logging.Logger, level: int) -> None:
        self._original = original
        self._logger = logger
        self._level = level

    def write(self, message: str) -> int:
        if not message:
            return 0
        try:
            written = self._original.write(message)
        except _STREAM_ERRORS:
            written = 0
        if "Traceback (most recent call last):" in message:
            self._logger.log(logging.ERROR, redact_sensitive(message.rstrip()))
        else:
            for line in message.splitlines():
                if line:
                    self._logger.log(self._level, redact_sensitive(line))
        # print() often splits content + trailing "\n" into two write()s;
        # blank ends must not create empty session_log rows in the UI.
        stripped = message.rstrip()
        if stripped:
            session_log.write(redact_sensitive(stripped))
        with contextlib.suppress(*_STREAM_ERRORS):
            self._original.flush()
        return written

    def flush(self) -> None:
        with contextlib.suppress(*_STREAM_ERRORS):
            self._original.flush()

    def isatty(self) -> bool:
        return bool(getattr(self._original, "isatty", lambda: False)())

    def __getattr__(self, name: str):
        if name in ("close", "writelines", "truncate", "detach", "__del__"):
            raise AttributeError(f"_TeeWriter does not support '{name}'")
        return getattr(self._original, name)


_initialized = False
_init_lock = threading.Lock()
_original_stdout: TextIO | None = None
_original_stderr: TextIO | None = None


def _install_excepthook(logger: logging.Logger) -> None:
    """把未捕获异常整成一条 ERROR 日志（避免 traceback 每行都污染）。"""

    def hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        stream = _protected_stderr()
        if stream is not None:
            try:
                stream.write(tb_text)
                stream.flush()
            except _STREAM_ERRORS:
                pass
        logger.error(tb_text.rstrip())

    sys.excepthook = hook


def setup_logging(logs_dir: Path, level: int = logging.INFO, retention_days: int = 0) -> logging.Logger:
    """初始化日志：把 stdout/stderr 同时写到控制台和 logs/YYYY-MM-DD-HH.log。

    - 跨小时自动切到新文件，无需重启
    - 多次调用是幂等的
    - 文件创建失败时退化为只在控制台输出
    - 注册 sys.excepthook：未捕获异常整成一条 ERROR 日志
    """
    global _initialized, _original_stdout, _original_stderr
    logger = logging.getLogger(_LOGGER_NAME)
    logger.setLevel(level)

    with _init_lock:
        if _initialized:
            return logger

        try:
            logger.addHandler(_HourlyFileHandler(logs_dir, retention_days=retention_days))
        except _STREAM_ERRORS as e:
            stream = _protected_stderr()
            if stream is not None:
                with contextlib.suppress(*_STREAM_ERRORS):
                    stream.write(t("log.create_failed", {"detail": e}) + "\n")

        _original_stdout = sys.stdout
        _original_stderr = sys.stderr
        sys.stdout = _TeeWriter(sys.stdout, logger, logging.INFO)
        sys.stderr = _TeeWriter(sys.stderr, logger, logging.WARNING)
        _install_excepthook(logger)
        _initialized = True

    return logger


def teardown_logging() -> None:
    """恢复 sys.stdout/stderr 到原始流，重置初始化标志。

    供 pytest 清理用（capsys 需要原始 stream）。
    """
    global _initialized, _original_stdout, _original_stderr
    with _init_lock:
        if not _initialized:
            return
        if _original_stdout is not None:
            sys.stdout = _original_stdout
            _original_stdout = None
        if _original_stderr is not None:
            sys.stderr = _original_stderr
            _original_stderr = None
        sys.excepthook = sys.__excepthook__
        _initialized = False


def clear_disk_logs(logs_dir: Path) -> int:
    """Clear hourly logs under *logs_dir*.

    The current hour's file is truncated in place: an open ``_HourlyFileHandler``
    keeps writing to the same inode, so later lines stay readable on POSIX.
    Older hourly files are unlinked. Returns the number of files cleared.
    """
    if not logs_dir.is_dir():
        return 0
    current_name = f"{datetime.now().strftime('%Y-%m-%d-%H')}.log"
    cleared = 0
    for path in sorted(logs_dir.iterdir()):
        if path.name != current_name and not _valid_log_name(path.name):
            continue
        try:
            if path.name == current_name:
                hour_key = path.name[:-4]
                handlers = [
                    h
                    for h in logging.getLogger(_LOGGER_NAME).handlers
                    if isinstance(h, _HourlyFileHandler)
                    and h._current_hour == hour_key
                    and h._current_file is not None
                    and getattr(h._current_file, "name", None) is not None
                    and Path(h._current_file.name).resolve() == path.resolve()
                ]
                if handlers:
                    for handler in handlers:
                        assert handler._current_file is not None
                        handler._current_file.seek(0)
                        handler._current_file.truncate(0)
                        handler._quota_warned = False
                else:
                    with path.open("w", encoding="utf-8"):
                        pass
            else:
                path.unlink()
        except OSError:
            continue
        cleared += 1
    return cleared


def format_size(num_bytes: float) -> str:
    """人类可读体积：1.2 MB / 456 KB / 0 B。"""
    if num_bytes < 1024:
        return f"{int(num_bytes)} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def format_duration(seconds: float) -> str:
    """紧凑时长：45s / 1m23s / 1h02m03s。"""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        m, s = divmod(seconds, 60)
        return f"{m}m{s:02d}s"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s"


class timed:
    """上下文管理器：进入时打印起始时间戳，退出时打印耗时。

    用法::

        with timed("压缩 GL010683.mp4"):
            compress(...)

    输出::

        [压缩 GL010683.mp4] 起始 21:52:30
        [压缩 GL010683.mp4] 完成 用时 1m23s

    也可在 with 块内读 `t.elapsed` 获取当前已耗时。
    """

    def __init__(self, label: str) -> None:
        self._label = label
        self._t0 = 0.0

    def __enter__(self) -> timed:
        self._t0 = time.monotonic()
        print(t("log.timed.start", {"label": self._label, "time": datetime.now().strftime("%H:%M:%S")}))
        return self

    def __exit__(self, *exc) -> None:
        elapsed = time.monotonic() - self._t0
        print(t("log.timed.done", {"label": self._label, "duration": format_duration(elapsed)}))

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._t0
