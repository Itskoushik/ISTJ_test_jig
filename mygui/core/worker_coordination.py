"""Bounded waits used before hardware cleanup or session retirement."""

from PyQt5.QtCore import QThread


DEFAULT_WORKER_WAIT_MS = 30000
DEFAULT_RECONNECT_LOCK_WAIT_SECONDS = 12.0


def wait_for_worker(worker, label: str, timeout_ms: int = DEFAULT_WORKER_WAIT_MS) -> bool:
    """Return once a worker is stopped, or fail without allowing cleanup onward."""
    if worker is None or worker is QThread.currentThread():
        return True
    try:
        running = worker.isRunning()
    except RuntimeError:
        return True
    if not running:
        return True
    if worker.wait(timeout_ms):
        return True
    raise TimeoutError(f"Timed out after {timeout_ms} ms waiting for {label}; hardware cleanup was not started")


def acquire_reconnect_lock(lock, label: str,
                           timeout_seconds: float = DEFAULT_RECONNECT_LOCK_WAIT_SECONDS) -> bool:
    """Wait a bounded time for a reconnect operation to relinquish its lock."""
    if lock is None:
        return True
    if not lock.acquire(timeout=timeout_seconds):
        raise TimeoutError(
            f"Timed out after {timeout_seconds:g} seconds waiting for {label}; hardware cleanup was not started"
        )
    lock.release()
    return True
