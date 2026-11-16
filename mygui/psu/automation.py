"""Unsupported legacy PSU automation entry points.

The old functions issued multi-command sequences through ``psu_send_command``
one command at a time. That API cannot guarantee channel-selection atomicity.
Production screens use ``PSUAutomation`` and ``run_psu_transaction`` instead.
These names remain as fail-fast compatibility stubs so a legacy direct caller
cannot silently energize or de-energize hardware unsafely.
"""


def _unsupported(name):
    raise RuntimeError(
        f"psu.automation.{name} is unsupported: use the screen PSU transaction workflow"
    )


def worker_channel_1(screen):
    return _unsupported("worker_channel_1")


def worker_ch2_28v(screen):
    return _unsupported("worker_ch2_28v")


def worker_ch2_12v(screen):
    return _unsupported("worker_ch2_12v")


def worker_ch2_5v(screen):
    return _unsupported("worker_ch2_5v")


def run_channel_sequence(screen, channel: int):
    return _unsupported("run_channel_sequence")
