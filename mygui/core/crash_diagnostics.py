"""Low-overhead lifecycle and crash diagnostics for the HAL application.

Events are serialized by a daemon writer thread so screen and worker callbacks
only enqueue a small JSON record. This logger intentionally records lifecycle
metadata, not instrument command payloads or operator data.
"""
from __future__ import annotations

import atexit
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import traceback
import uuid

SESSION_ID = uuid.uuid4().hex
_RUNS = {}
_RUN_SUMMARIES = {}
_RUNS_LOCK = threading.RLock()
_LOGGER = None
_INSTALL_LOCK = threading.Lock()
_HOOKS_INSTALLED = False


def _log_path() -> Path:
    """Return an absolute per-session path under the application's writable db tree."""
    try:
        from core.paths import APP_DATA_DIR
        data_root = Path(APP_DATA_DIR)
    except Exception:
        # Keep a source-mode fallback independent of the process working dir.
        # Packaged builds normally use core.paths, which resolves AppData.
        configured = os.environ.get("ISTJ_APP_DATA_DIR")
        if configured:
            data_root = Path(configured).expanduser()
        elif getattr(sys, "frozen", False):
            user_root = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
            if not user_root:
                raise RuntimeError("ISTJ runtime data directory is unavailable")
            data_root = Path(user_root) / "Harvel Systems" / "ISTJ"
        else:
            data_root = Path(__file__).resolve().parents[1] / "app_data"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return (data_root.resolve() / "db" / "crash_logs" /
            f"crash_{timestamp}_{SESSION_ID}.log").resolve()


def _report_log_failure(path: Path, exc: BaseException) -> None:
    """Report an unavailable diagnostics directory without creating a second log."""
    message = (f"Crash diagnostic log could not be created at {path}: "
               f"{type(exc).__name__}: {exc}")
    try:
        from core.bootstrap_logging import _LOGGER as startup_logger
        startup_logger.error(message)
        return
    except Exception:
        pass
    for stream in (getattr(sys, "stderr", None), getattr(sys, "__stderr__", None)):
        try:
            if stream is not None:
                stream.write(message + "\n")
                stream.flush()
                return
        except Exception:
            continue


class _AsyncDiagnosticWriter:
    def __init__(self, path: Path):
        self.path = path
        self._queue = queue.SimpleQueue()
        self._thread = threading.Thread(
            target=self._write_loop, name="CrashDiagnosticWriter", daemon=True,
        )
        self._thread.start()

    def emit(self, record: dict) -> None:
        try:
            self._queue.put_nowait(record)
        except Exception:
            pass

    def _write_loop(self):
        stream = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            stream = self.path.open("x", encoding="utf-8", buffering=1)
        except Exception as exc:
            _report_log_failure(self.path, exc)
        while True:
            item = self._queue.get()
            if item is None:
                break
            if isinstance(item, tuple) and len(item) == 2 and item[0] == "__flush__":
                if stream is not None:
                    try:
                        stream.flush()
                    except Exception:
                        pass
                item[1].set()
                continue
            try:
                registry = item.pop("_registry_obj", None)
                owner = item.pop("_owner_obj", None)
                if registry is not None or owner is not None:
                    item["resources"] = _resource_snapshot(registry, owner)
                if stream is None:
                    continue
                stream.write(json.dumps(item, ensure_ascii=True, default=str) + "\n")
                if item.get("event") in ("UNHANDLED_EXCEPTION", "QT_FATAL", "APPLICATION_ABOUT_TO_QUIT"):
                    stream.flush()
            except Exception:
                # Diagnostics must never interrupt a test or shutdown path.
                continue
        if stream is not None:
            try:
                stream.flush()
                stream.close()
            except Exception:
                pass

    def flush(self, timeout: float = 0.5) -> None:
        """Wait briefly for records already queued; never used on routine events."""
        marker = threading.Event()
        self._queue.put(("__flush__", marker))
        marker.wait(max(0.0, timeout))


def _diagnostics() -> _AsyncDiagnosticWriter:
    global _LOGGER
    if _LOGGER is None:
        with _INSTALL_LOCK:
            if _LOGGER is None:
                _LOGGER = _AsyncDiagnosticWriter(_log_path())
    return _LOGGER


def current_run_id(screen=None):
    if screen is None:
        return None
    with _RUNS_LOCK:
        run = _RUNS.get(id(screen))
        return run[0] if run else None


def begin_test_run(screen, mode: str, registry=None, owner=None) -> str:
    run_id = uuid.uuid4().hex
    with _RUNS_LOCK:
        _RUNS[id(screen)] = (run_id, str(mode))
        _RUN_SUMMARIES[run_id] = {"started_monotonic": time.monotonic(), "events": {}}
    event("TEST_RUN_STARTED", screen=screen, mode=mode, registry=registry, owner=owner)
    return run_id


def end_test_run(screen, outcome: str, registry=None, owner=None) -> None:
    event("TEST_RUN_COMPLETED", screen=screen, outcome=outcome, registry=registry, owner=owner)
    with _RUNS_LOCK:
        run = _RUNS.get(id(screen))
        summary = dict(_RUN_SUMMARIES.get(run[0], {})) if run else None
    if run and summary:
        event("TEST_RUN_SUMMARY", screen=screen, outcome=outcome,
              elapsed_ms=round((time.monotonic() - summary["started_monotonic"]) * 1000, 1),
              event_counts=summary["events"])
        with _RUNS_LOCK:
            _RUNS.pop(id(screen), None)
            _RUN_SUMMARIES.pop(run[0], None)


def _resource_snapshot(registry=None, owner=None) -> dict:
    result = {}
    if registry is not None:
        try:
            for key, session in registry.snapshot().items():
                raw_identity = session.identity
                safe_identity = None
                if raw_identity:
                    # VISA *IDN? commonly includes a serial number and firmware
                    # payload; retain only vendor/model for incident correlation.
                    safe_identity = ",".join(
                        part.strip() for part in str(raw_identity).split(",")[:2]
                    )[:100]
                result[key] = {
                    "connected": bool(session.connected),
                    "generation": session.generation,
                    "identity": safe_identity,
                    "handle_type": type(session.handle).__name__ if session.handle is not None else None,
                    "resource_manager_owner": session.resource_manager_owner,
                }
        except Exception as exc:
            result["registry_error"] = type(exc).__name__
    if owner is not None:
        result["psu_owner"] = {
            "type": type(owner).__name__,
            "object_id": hex(id(owner)),
            "session_generation": getattr(owner, "psu_session_generation", None),
            "has_handle": getattr(owner, "psu_inst", None) is not None,
        }
    try:
        from core.relay_state_tracker import RelayStateTracker
        relay_states = RelayStateTracker.snapshot()
        relay_generation = None
        if registry is not None:
            try:
                relay_generation = registry.get("istj").generation
            except Exception:
                pass
        result["relay"] = {
            "owner": "STM32RelayController",
            "generation": relay_generation,
            "tracked_groups": len(relay_states),
            "states": relay_states,
        }
    except Exception:
        pass
    return result


def event(name: str, *, screen=None, mode=None, registry=None, owner=None, **details) -> None:
    """Queue one safe lifecycle record. Avoid passing command or user payloads."""
    try:
        run_id = current_run_id(screen)
        with _RUNS_LOCK:
            run = _RUNS.get(id(screen)) if screen is not None else None
        screen_name = type(screen).__name__ if screen is not None else None
        try:
            qthread = threading.current_thread()
            thread_name = qthread.name
            thread_id = threading.get_ident()
        except Exception:
            thread_name, thread_id = "unknown", None
        record = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + f".{int(time.time_ns() % 1_000_000_000 / 1_000_000):03d}",
            "session_id": SESSION_ID,
            "pid": os.getpid(),
            "run_id": run_id,
            "screen": screen_name,
            "screen_id": hex(id(screen)) if screen is not None else None,
            "mode": mode or (run[1] if run else None),
            "thread_id": thread_id,
            "thread_name": thread_name,
            "event": str(name),
            "resources": None,
        }
        # Registry locks and relay-state snapshots are read by the logger
        # thread so a GUI signal handler never waits on hardware-adjacent state.
        if registry is not None:
            record["_registry_obj"] = registry
        if owner is not None:
            record["_owner_obj"] = owner
        # Details are intentionally limited to scalar metadata supplied at call sites.
        def safe_detail(value, depth=0):
            if depth > 3:
                return "<max-depth>"
            if value is None or isinstance(value, (str, int, float, bool)):
                return value if not isinstance(value, str) or len(value) <= 12000 else value[:12000]
            if isinstance(value, dict):
                return {str(k)[:80]: safe_detail(v, depth + 1)
                        for k, v in list(value.items())[:80]}
            if isinstance(value, (tuple, list)):
                return [safe_detail(v, depth + 1) for v in value[:80]]
            return f"<{type(value).__name__}>"
        for key, value in details.items():
            record[key] = safe_detail(value)
        if run:
            with _RUNS_LOCK:
                summary = _RUN_SUMMARIES.get(run[0])
                if summary is not None:
                    summary["events"][str(name)] = summary["events"].get(str(name), 0) + 1
        _diagnostics().emit(record)
    except Exception:
        pass


def track_worker(worker, *, label: str, screen=None, mode=None, registry=None, owner=None) -> None:
    """Record creation/start/finish for a QThread without changing its behavior."""
    event("WORKER_CREATED", screen=screen, mode=mode, registry=registry, owner=owner,
          worker=label, worker_id=hex(id(worker)))
    if isinstance(worker, threading.Thread):
        if not getattr(worker, "_istj_diagnostics_wrapped", False):
            original_run = getattr(worker, "run", None)
            # Unit harnesses sometimes replace Thread with a synchronous
            # stand-in. Record its creation without changing that stand-in.
            if not callable(original_run):
                return
            def _run_with_diagnostics():
                event("WORKER_STARTED", screen=screen, mode=mode, registry=registry,
                      owner=owner, worker=label, worker_id=hex(id(worker)))
                try:
                    return original_run()
                except BaseException as exc:
                    log_exception(type(exc), exc, exc.__traceback__, source=f"worker:{label}")
                    raise
                finally:
                    event("WORKER_FINISHED", screen=screen, mode=mode, registry=registry,
                          owner=owner, worker=label, worker_id=hex(id(worker)))
            worker.run = _run_with_diagnostics
            worker._istj_diagnostics_wrapped = True
        return
    started = getattr(worker, "started", None)
    finished = getattr(worker, "finished", None)
    worker_id = hex(id(worker))
    if started is not None:
        try:
            def _on_started(*_signal_args, wid=worker_id, n=label, s=screen,
                            m=mode, r=registry, o=owner):
                event("WORKER_STARTED", screen=s, mode=m, registry=r, owner=o,
                      worker=n, worker_id=wid)
            started.connect(_on_started)
        except Exception:
            pass
    if finished is not None:
        try:
            def _on_finished(*_signal_args, wid=worker_id, n=label, s=screen,
                             m=mode, r=registry, o=owner):
                event("WORKER_FINISHED", screen=s, mode=m, registry=r, owner=o,
                      worker=n, worker_id=wid)
            finished.connect(_on_finished)
        except Exception:
            pass
    for signal_name in ("failed", "error", "failure"):
        signal = getattr(worker, signal_name, None)
        connect = getattr(signal, "connect", None)
        if not callable(connect):
            continue
        try:
            connect(lambda *args, n=label, s=screen, m=mode, r=registry, o=owner:
                    event("WORKER_REPORTED_FAILURE", screen=s, mode=m, registry=r, owner=o,
                          worker=n, argument_types=[type(arg).__name__ for arg in args]))
        except Exception:
            pass


def log_exception(exc_type, exc, tb, *, source: str) -> None:
    try:
        event("UNHANDLED_EXCEPTION", source=source, exception_type=getattr(exc_type, "__name__", str(exc_type)),
              traceback="".join(traceback.format_exception(exc_type, exc, tb)))
        _diagnostics().flush(0.75)
    except Exception:
        pass


def inspect_windows_dump_policy() -> dict:
    """Read (never modify) Windows WER LocalDumps policy for this executable."""
    if os.name != "nt":
        return {"supported": False}
    try:
        import winreg
        executable_name = Path(sys.executable).name
        base = r"SOFTWARE\Microsoft\Windows\Windows Error Reporting\LocalDumps"
        values = {}
        for key_path in (base + "\\" + executable_name, base):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                    for name in ("DumpFolder", "DumpCount", "DumpType"):
                        try:
                            values[name] = winreg.QueryValueEx(key, name)[0]
                        except OSError:
                            pass
                    if values:
                        break
            except OSError:
                continue
        return {"supported": True, "configured": bool(values), "values": values,
                "configuration_requires_admin": True}
    except Exception as exc:
        return {"supported": True, "configured": False, "inspection_error": type(exc).__name__}


def install_crash_diagnostics() -> Path | None:
    """Install dedicated logger and chain Python exception hooks once."""
    global _HOOKS_INSTALLED
    logger = _diagnostics()
    path = logger.path
    event("DIAGNOSTICS_INSTALLED", dump_policy=inspect_windows_dump_policy())
    if _HOOKS_INSTALLED:
        return path
    previous_sys_hook = sys.excepthook
    if not getattr(previous_sys_hook, "_istj_crash_diagnostics", False):
        def _sys_hook(exc_type, exc, tb):
            log_exception(exc_type, exc, tb, source="sys.excepthook")
            previous_sys_hook(exc_type, exc, tb)
        _sys_hook._istj_crash_diagnostics = True
        sys.excepthook = _sys_hook
    if hasattr(threading, "excepthook"):
        previous_thread_hook = threading.excepthook
        if not getattr(previous_thread_hook, "_istj_crash_diagnostics", False):
            def _thread_hook(args):
                log_exception(args.exc_type, args.exc_value, args.exc_traceback,
                              source=f"threading.excepthook:{getattr(args.thread, 'name', 'unknown')}")
                previous_thread_hook(args)
            _thread_hook._istj_crash_diagnostics = True
            threading.excepthook = _thread_hook
    def _on_process_exit():
        event("PROCESS_EXIT", status="atexit_handler_invoked",
              last_exception_type=getattr(sys, "last_type", None).__name__
              if getattr(sys, "last_type", None) else None)
        try:
            _diagnostics().flush(0.75)
        except Exception:
            pass
    atexit.register(_on_process_exit)
    _HOOKS_INSTALLED = True
    return path

