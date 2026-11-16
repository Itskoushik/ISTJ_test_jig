"""Compatibility hooks for relay-state tracking.

STM32RelayController owns relay retries and hardware recovery. This module
records acknowledged commands without adding another retry layer.
"""

from core.stm32_commands import STM32RelayController
from core.relay_state_tracker import RelayStateTracker

_screen_ref = None
_original_send_with_retry = None
_original_send_with_retry_self_test = None


def install_relay_hooks(screen):
    global _screen_ref, _original_send_with_retry, _original_send_with_retry_self_test

    _screen_ref = screen
    if _original_send_with_retry is None:
        _original_send_with_retry = STM32RelayController.send_with_retry

    original = _original_send_with_retry
    original_func = original.__func__ if hasattr(original, "__func__") else original

    def patched_send_with_retry(cls, cmd_func, retries: int = 3) -> bool:
        # Do not issue a second attempt here. The controller's implementation
        # already owns the complete Retry/Abort, PSU, and ISTJ recovery flow.
        # A wrapper retry can race recovery and duplicate the interrupted relay.
        ok = original_func(cls, cmd_func, retries)
        if ok and _screen_ref is not None:
            command_name = getattr(cmd_func, "__name__", str(cmd_func))
            RelayStateTracker.record(command_name, cmd_func)
        return ok

    STM32RelayController.send_with_retry = classmethod(patched_send_with_retry)

    # Equipment Self Test uses the controller's self-test retry entry point.
    # Bridge its acknowledged commands into the same tracker used by
    # Full/Single Test so recovery snapshots have one authoritative source.
    if _original_send_with_retry_self_test is None:
        _original_send_with_retry_self_test = STM32RelayController.send_with_retry_self_test
    original_self_test = _original_send_with_retry_self_test
    original_self_test_func = (
        original_self_test.__func__
        if hasattr(original_self_test, "__func__") else original_self_test
    )

    def patched_send_with_retry_self_test(cls, cmd_func, retries: int = 3) -> bool:
        ok = original_self_test_func(cls, cmd_func, retries)
        if ok and _screen_ref is not None:
            command_name = getattr(cmd_func, "__name__", str(cmd_func))
            RelayStateTracker.record(command_name, cmd_func)
        return ok

    STM32RelayController.send_with_retry_self_test = classmethod(
        patched_send_with_retry_self_test
    )


def remove_relay_hooks():
    global _screen_ref, _original_send_with_retry, _original_send_with_retry_self_test

    if _original_send_with_retry is not None:
        STM32RelayController.send_with_retry = _original_send_with_retry
        _original_send_with_retry = None

    if _original_send_with_retry_self_test is not None:
        STM32RelayController.send_with_retry_self_test = _original_send_with_retry_self_test
        _original_send_with_retry_self_test = None

    _screen_ref = None
