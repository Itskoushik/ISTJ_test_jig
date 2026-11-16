from __future__ import annotations

import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import oscilloscope_helper
from devices.oscilloscope_connection import OscilloscopeConnection
from devices.device_monitor import DeviceMonitor


class OscilloscopeSerializationTests(unittest.TestCase):
    def test_concurrent_queries_are_serialized_on_shared_instrument_lock(self):
        active = 0
        maximum = 0
        state_lock = threading.Lock()
        calls = []

        class Instrument:
            def query(self, command):
                nonlocal active, maximum
                with state_lock:
                    active += 1
                    maximum = max(maximum, active)
                    calls.append(command)
                time.sleep(0.04)
                with state_lock:
                    active -= 1
                return command

        class Connection:
            instrument = Instrument()
            def is_connected(self):
                return self.instrument is not None

        screen = SimpleNamespace(
            abort_event=threading.Event(), osc_conn=Connection(),
        )
        results = []
        workers = [threading.Thread(
            target=lambda command=cmd: results.append(
                oscilloscope_helper.osc_query_with_recovery(screen, command)
            )
        ) for cmd in ("Q1?", "Q2?")]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(2)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(maximum, 1)
        self.assertCountEqual(results, ["Q1?", "Q2?"])

    def test_multi_command_write_group_cannot_be_interleaved(self):
        events = []
        class Instrument:
            def write(self, command):
                events.append(command)
                time.sleep(0.03)
            def query(self, command):
                events.append(command)
                return "OK"

        class Connection:
            instrument = Instrument()
            def is_connected(self):
                return self.instrument is not None

        screen = SimpleNamespace(
            abort_event=threading.Event(), osc_conn=Connection(),
        )
        writer = threading.Thread(
            target=oscilloscope_helper.osc_write_transaction,
            args=(screen, ("W1", "W2", "W3")),
        )
        reader = threading.Thread(
            target=oscilloscope_helper.osc_query_with_recovery,
            args=(screen, "Q?"),
        )
        writer.start()
        time.sleep(0.01)
        reader.start()
        writer.join(2)
        reader.join(2)
        self.assertFalse(writer.is_alive())
        self.assertFalse(reader.is_alive())
        self.assertIn(events, [["W1", "W2", "W3", "Q?"], ["Q?", "W1", "W2", "W3"]])

    def test_close_waits_until_active_io_finishes(self):
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()

        class Instrument:
            def query(self, _command):
                entered.set()
                release.wait(2)
                return "OK"
            def close(self):
                closed.set()

        conn = OscilloscopeConnection.__new__(OscilloscopeConnection)
        conn.instrument = Instrument()
        conn.rm = None
        conn.identification = None
        conn.resource_string = "USB::scope"
        screen = SimpleNamespace(abort_event=threading.Event(), osc_conn=conn)
        io = threading.Thread(
            target=oscilloscope_helper.osc_query_with_recovery,
            args=(screen, "MEAS?"),
        )
        io.start()
        self.assertTrue(entered.wait(1))
        closing = threading.Thread(target=conn.close_instrument_only)
        closing.start()
        time.sleep(0.05)
        self.assertFalse(closed.is_set())
        release.set()
        io.join(2)
        closing.join(2)
        self.assertTrue(closed.is_set())
        self.assertIsNone(conn.instrument)


    def test_ambiguous_write_recovers_without_replaying_command(self):
        class Instrument:
            def __init__(self):
                self.write_calls = []
                self.close_calls = 0
            def write(self, command):
                self.write_calls.append(command)
                raise TimeoutError("VISA timeout")
            def close(self):
                self.close_calls += 1

        class Connection:
            def __init__(self, instrument):
                self.instrument = instrument
            def is_connected(self):
                return self.instrument is not None

        instrument = Instrument()
        screen = SimpleNamespace(
            abort_event=threading.Event(), osc_conn=Connection(instrument),
        )
        with patch.object(
            oscilloscope_helper, "_recover_oscilloscope_connection", return_value=True
        ) as recover:
            with self.assertRaises(oscilloscope_helper.OscilloscopeAmbiguousWriteError):
                oscilloscope_helper.osc_write_with_recovery(screen, "AUTOSet EXECute")
        self.assertEqual(instrument.write_calls, ["AUTOSet EXECute"])
        self.assertEqual(instrument.close_calls, 1)
        recover.assert_called_once_with(screen)

    def test_invalid_visa_object_is_recovered_and_query_uses_replacement_session(self):
        from pyvisa.constants import VI_ERROR_INV_OBJECT
        from pyvisa.errors import VisaIOError

        class Instrument:
            def __init__(self, response=None, error=None):
                self.response = response
                self.error = error
                self.queries = []
            def query(self, command):
                self.queries.append(command)
                if self.error is not None:
                    raise self.error
                return self.response

        class Connection:
            def __init__(self, instrument, resource="USB::TEK::SCOPE"):
                self.instrument = instrument
                self.resource_string = resource
            def is_connected(self):
                return self.instrument is not None

        stale = Instrument(error=VisaIOError(VI_ERROR_INV_OBJECT))
        replacement = Instrument(response="TEKTRONIX,TBS1072C,123,1.0")
        screen = SimpleNamespace(
            abort_event=threading.Event(), osc_conn=Connection(stale),
        )
        recovery_calls = []
        def recover(target):
            recovery_calls.append(target)
            target.osc_conn = Connection(replacement)
            return True

        with patch.object(oscilloscope_helper, "_recover_oscilloscope_connection",
                          side_effect=recover):
            result = oscilloscope_helper.osc_query_with_recovery(screen, "*IDN?")

        self.assertEqual(result, "TEKTRONIX,TBS1072C,123,1.0")
        self.assertEqual(stale.queries, ["*IDN?"])
        self.assertEqual(replacement.queries, ["*IDN?"])
        self.assertEqual(recovery_calls, [screen])

    def test_nested_connection_helpers_use_reentrant_lock(self):
        class Instrument:
            def query(self, command):
                return "1" if command == "*OPC?" else "TEKTRONIX,TBS,123,1.0"

        conn = OscilloscopeConnection.__new__(OscilloscopeConnection)
        conn.instrument = Instrument()
        conn.identification = None
        conn.resource_string = "USB::scope"
        with oscilloscope_helper.OSC_IO_LOCK:
            self.assertEqual(conn.query_scpi_command("*IDN?"), "TEKTRONIX,TBS,123,1.0")
            self.assertTrue(conn._validate_communication())

    def test_device_monitor_reconnect_yields_to_test_recovery(self):
        from devices.oscilloscope_connection import OSC_RECOVERY_LOCK
        self.assertTrue(OSC_RECOVERY_LOCK.acquire(blocking=False))
        try:
            self.assertFalse(DeviceMonitor._try_reconnect_oscilloscope(object()))
        finally:
            OSC_RECOVERY_LOCK.release()

    def test_device_monitor_reconnect_defers_while_test_owns_scope_session(self):
        from devices.oscilloscope_connection import OSC_SESSION_LOCK
        held = threading.Event()
        release = threading.Event()

        def own_session():
            with OSC_SESSION_LOCK:
                held.set()
                release.wait(2)

        owner = threading.Thread(target=own_session)
        owner.start()
        self.assertTrue(held.wait(1))
        try:
            self.assertFalse(DeviceMonitor._try_reconnect_oscilloscope(object()))
        finally:
            release.set()
            owner.join(2)
        self.assertFalse(owner.is_alive())

    def test_removed_scope_handle_is_not_closed_during_active_test_lease(self):
        from devices.device_monitor import _DeviceRemovalThread
        from devices.device_types import DeviceType
        from devices.oscilloscope_connection import OSC_SESSION_LOCK

        close_started = threading.Event()
        close_completed = threading.Event()

        class Handle:
            def close(self):
                close_started.set()
                close_completed.set()

        monitor = SimpleNamespace(
            _lifecycle_generation=1,
            _reconnect_generations={},
            _remove_dead_listener=Mock(return_value=True),
            registry=SimpleNamespace(get=Mock(return_value=SimpleNamespace(
                handle=None, connected=False,
            ))),
        )
        removal = _DeviceRemovalThread(
            monitor, "Oscilloscope", DeviceType.OSC, "oscilloscope", Handle(),
        )
        OSC_SESSION_LOCK.acquire()
        try:
            worker = threading.Thread(target=removal.run)
            worker.start()
            time.sleep(0.05)
            self.assertFalse(close_started.is_set())
        finally:
            OSC_SESSION_LOCK.release()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(close_completed.is_set())

    def test_failed_scope_recovery_returns_failure_without_repeating_forever(self):
        screen = SimpleNamespace(
            abort_event=threading.Event(), osc_conn=None,
            log_signal=SimpleNamespace(emit=Mock()),
        )
        with patch.object(oscilloscope_helper, "_try_silent_reconnect", return_value=False), \
             patch.object(oscilloscope_helper, "_show_osc_reconnect_popup_and_wait", return_value=False):
            self.assertFalse(oscilloscope_helper._recover_oscilloscope_connection(screen))


if __name__ == "__main__":
    unittest.main()
