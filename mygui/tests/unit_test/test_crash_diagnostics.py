import json
import re
import threading
import time

from core import crash_diagnostics as diagnostics
from core import paths


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_session_log_path_is_absolute_and_under_runtime_db(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "APP_DATA_DIR", tmp_path)
    path = diagnostics._log_path()

    assert path.is_absolute()
    assert path.parent == (tmp_path / "db" / "crash_logs").resolve()
    assert re.fullmatch(r"crash_\d{8}_\d{6}_[0-9a-f]{32}\.log", path.name)

    writer = diagnostics._AsyncDiagnosticWriter(path)
    writer.emit({"event": "TEST_LOG_CREATED", "session_id": diagnostics.SESSION_ID})
    writer.flush(1.0)
    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[0])["event"] == "TEST_LOG_CREATED"


def test_event_writes_lifecycle_metadata_off_caller_thread(tmp_path, monkeypatch):
    path = tmp_path / "diagnostics.jsonl"
    writer = diagnostics._AsyncDiagnosticWriter(path)
    monkeypatch.setattr(diagnostics, "_diagnostics", lambda: writer)

    screen = object()
    run_id = diagnostics.begin_test_run(screen, "Full Test / Station Box")
    diagnostics.event("WORKER_CREATED", screen=screen, worker="fake-worker")
    diagnostics.end_test_run(screen, "PASS")
    writer.flush(1.0)

    records = _records(path)
    assert records[0]["event"] == "TEST_RUN_STARTED"
    assert records[0]["run_id"] == run_id
    assert records[0]["session_id"] == diagnostics.SESSION_ID
    assert records[0]["pid"] > 0
    assert records[0]["thread_id"]
    assert records[0]["thread_name"]
    assert records[1]["event"] == "WORKER_CREATED"
    assert records[1]["run_id"] == run_id
    assert records[2]["event"] == "TEST_RUN_COMPLETED"
    assert records[3]["event"] == "TEST_RUN_SUMMARY"
    assert records[3]["run_id"] == run_id
    assert records[3]["event_counts"]["WORKER_CREATED"] == 1
    assert diagnostics.current_run_id(screen) is None


def test_event_does_not_wait_for_resource_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "diagnostics.jsonl"
    writer = diagnostics._AsyncDiagnosticWriter(path)
    monkeypatch.setattr(diagnostics, "_diagnostics", lambda: writer)
    entered = threading.Event()
    release = threading.Event()

    def slow_snapshot(*_args):
        entered.set()
        release.wait(1.0)
        return {}

    monkeypatch.setattr(diagnostics, "_resource_snapshot", slow_snapshot)
    started = time.perf_counter()
    diagnostics.event("RESOURCE_PROBE", registry=object())
    elapsed = time.perf_counter() - started
    assert elapsed < 0.25
    assert entered.wait(1.0)
    release.set()
    writer.flush(1.0)
    assert _records(path)[0]["event"] == "RESOURCE_PROBE"


def test_thread_worker_exception_is_logged_and_still_reaches_thread_hook(tmp_path, monkeypatch):
    path = tmp_path / "diagnostics.jsonl"
    writer = diagnostics._AsyncDiagnosticWriter(path)
    monkeypatch.setattr(diagnostics, "_diagnostics", lambda: writer)
    observed = []
    finished = threading.Event()
    original_hook = threading.excepthook
    monkeypatch.setattr(threading, "excepthook", lambda args: observed.append(args.exc_value))

    def fail():
        raise RuntimeError("diagnostic test failure")

    worker = threading.Thread(target=fail, name="DiagnosticTestWorker")
    diagnostics.track_worker(worker, label="DiagnosticTestWorker")
    worker.start()
    worker.join(timeout=2.0)
    finished.set()
    writer.flush(1.0)
    monkeypatch.setattr(threading, "excepthook", original_hook)

    records = _records(path)
    exception = next(item for item in records if item["event"] == "UNHANDLED_EXCEPTION")
    assert exception["source"] == "worker:DiagnosticTestWorker"
    assert "diagnostic test failure" in exception["traceback"]
    assert any(item["event"] == "WORKER_STARTED" for item in records)
    assert any(item["event"] == "WORKER_FINISHED" for item in records)
    assert observed and isinstance(observed[0], RuntimeError)
    assert finished.is_set()


def test_qthread_lifecycle_slots_accept_signal_arguments(tmp_path, monkeypatch):
    path = tmp_path / "diagnostics.jsonl"
    writer = diagnostics._AsyncDiagnosticWriter(path)
    monkeypatch.setattr(diagnostics, "_diagnostics", lambda: writer)

    class Signal:
        def __init__(self):
            self.callback = None

        def connect(self, callback):
            self.callback = callback

        def emit(self, *args):
            self.callback(*args)

    class Worker:
        started = Signal()
        finished = Signal()

    worker = Worker()
    diagnostics.track_worker(worker, label="SignalWorker")
    worker.started.emit(worker, True)
    worker.finished.emit(worker, True)
    writer.flush(1.0)
    assert [item["event"] for item in _records(path)] == [
        "WORKER_CREATED", "WORKER_STARTED", "WORKER_FINISHED",
    ]
