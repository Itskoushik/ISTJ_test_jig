"""Early, windowed-safe process logging for the ISTJ application."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import sys
import threading

_LOCK = threading.RLock()
_LOGGING_LOCAL = threading.local()
_LOGGER = logging.getLogger("istj")
_LOGGER.setLevel(logging.INFO)
_LOGGER.propagate = False
_INSTALLED = False
_LOG_PATH = None
_FILE_HANDLER = None
_FAULTHANDLER_FILE = None


def _log_directory() -> Path:
    app_data = os.environ.get("ISTJ_APP_DATA_DIR")
    if app_data:
        return Path(app_data) / "logs"
    root = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if root:
        base = Path(root) / "Harvel Systems" / "ISTJ"
    else:
        try:
            base = Path.home() / ".local" / "share" / "Harvel Systems" / "ISTJ"
        except Exception:
            base = Path(os.environ.get("TEMP") or os.environ.get("TMP") or ".") / "Harvel Systems" / "ISTJ"
    return base / "logs"

class _DiagnosticFormatter(logging.Formatter):
    def format(self, record):
        module = getattr(record, "source_module", record.name)
        line = (
            f"{self.formatTime(record, '%Y-%m-%d %H:%M:%S')} "
            f"{record.levelname:<8} [{module}] {record.getMessage()}"
        )
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


class _SafeOutput:
    """File-like stdout/stderr proxy that mirrors any real console safely."""

    def __init__(self, severity: int, module: str, console):
        self._severity = severity
        self._module = module
        self._console = console
        self._local = threading.local()

    @property
    def encoding(self):
        return getattr(self._console, "encoding", None) or "utf-8"

    @property
    def errors(self):
        return getattr(self._console, "errors", None) or "backslashreplace"

    def writable(self):
        return True

    def isatty(self):
        try:
            return bool(self._console and self._console.isatty())
        except Exception:
            return False

    def fileno(self):
        if self._console is None:
            raise OSError("No console stream is available")
        return self._console.fileno()

    def write(self, value):
        if not isinstance(value, str):
            value = str(value)
        if self._console is not None:
            try:
                self._console.write(value)
            except Exception:
                pass
        # StreamHandler calls sys.stderr if its target fails. Do not route that
        # internal diagnostic back into the same handler recursively.
        if getattr(_LOGGING_LOCAL, "active", False):
            return len(value)
        try:
            source_module = sys._getframe(1).f_globals.get("__name__", self._module)
        except Exception:
            source_module = self._module
        pending = getattr(self._local, "pending", "") + value
        self._local.pending = ""
        for line in pending.splitlines(keepends=True):
            if line.endswith(("\n", "\r")):
                _LOGGING_LOCAL.active = True
                try:
                    _LOGGER.log(
                        self._severity, line.rstrip("\r\n"),
                        extra={"source_module": source_module},
                    )
                finally:
                    _LOGGING_LOCAL.active = False
            else:
                self._local.pending += line
        return len(value)

    def flush(self):
        pending = getattr(self._local, "pending", "")
        if pending and not getattr(_LOGGING_LOCAL, "active", False):
            self._local.pending = ""
            _LOGGING_LOCAL.active = True
            try:
                _LOGGER.log(
                    self._severity, pending,
                    extra={"source_module": self._module},
                )
            finally:
                _LOGGING_LOCAL.active = False
        try:
            if self._console is not None:
                self._console.flush()
        except Exception:
            pass
        try:
            if _FILE_HANDLER is not None:
                _FILE_HANDLER.flush()
        except Exception:
            pass


def log_exception(label: str, exc_info=None) -> None:
    """Write a full traceback without relying on stderr."""
    try:
        if exc_info is None:
            exc_info = sys.exc_info()
        _LOGGING_LOCAL.active = True
        try:
            _LOGGER.error(
                "%s", label, exc_info=exc_info,
                extra={"source_module": "exception"},
            )
        finally:
            _LOGGING_LOCAL.active = False
        if _FILE_HANDLER is not None:
            _FILE_HANDLER.flush()
    except Exception:
        # A failure in the logger must not recursively invoke the logger.
        pass


def install_startup_logging() -> Path | None:
    """Install persistent diagnostics and global exception hooks once."""
    global _INSTALLED, _LOG_PATH, _FILE_HANDLER, _FAULTHANDLER_FILE
    with _LOCK:
        if _INSTALLED:
            return _LOG_PATH
        original_out, original_err = sys.stdout, sys.stderr
        try:
            directory = _log_directory()
            directory.mkdir(parents=True, exist_ok=True)
            _LOG_PATH = directory / "istj_startup.log"
            file_stream = open(_LOG_PATH, "a", encoding="utf-8", buffering=1)
            _FILE_HANDLER = logging.StreamHandler(file_stream)
            _FILE_HANDLER.setFormatter(_DiagnosticFormatter())
            _LOGGER.addHandler(_FILE_HANDLER)
        except Exception:
            try:
                fallback = Path(os.environ.get("TEMP") or os.environ.get("TMP") or ".") / "ISTJ-logs"
                fallback.mkdir(parents=True, exist_ok=True)
                _LOG_PATH = fallback / "istj_startup.log"
                _FILE_HANDLER = logging.StreamHandler(
                    open(_LOG_PATH, "a", encoding="utf-8", buffering=1)
                )
                _FILE_HANDLER.setFormatter(_DiagnosticFormatter())
                _LOGGER.addHandler(_FILE_HANDLER)
            except Exception:
                _LOG_PATH = None

        sys.stdout = _SafeOutput(logging.INFO, "stdout", original_out)
        sys.stderr = _SafeOutput(logging.ERROR, "stderr", original_err)

        def _sys_excepthook(exc_type, exc, tb):
            log_exception("Uncaught main-thread exception", (exc_type, exc, tb))

        sys.excepthook = _sys_excepthook
        if hasattr(threading, "excepthook"):
            def _thread_excepthook(args):
                log_exception(
                    f"Uncaught exception in thread {getattr(args.thread, 'name', '<unknown>')}",
                    (args.exc_type, args.exc_value, args.exc_traceback),
                )
            threading.excepthook = _thread_excepthook

        try:
            import faulthandler
            if _LOG_PATH is not None:
                _FAULTHANDLER_FILE = open(_LOG_PATH, "a", encoding="utf-8", buffering=1)
                faulthandler.enable(file=_FAULTHANDLER_FILE, all_threads=True)
        except Exception as exc:
            _LOGGER.warning("faulthandler installation failed: %s", exc)

        _INSTALLED = True
        _LOGGER.info(
            "Application startup logging installed; frozen=%s",
            bool(getattr(sys, "frozen", False)),
        )
        if _FILE_HANDLER is not None:
            _FILE_HANDLER.flush()
        return _LOG_PATH


def get_startup_log_path() -> Path | None:
    return _LOG_PATH