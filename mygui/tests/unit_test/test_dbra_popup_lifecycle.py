"""Mocked DBRA live-reading and operator-popup lifecycle regressions."""

import os
import threading
import unittest
from contextlib import contextmanager
from contextlib import redirect_stdout
from io import StringIO
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from devices import apx_analyzer
from screens import full_test_screen, single_test_interface


class _Signal:
    def __init__(self, on_emit=None):
        self.slot = None
        self.on_emit = on_emit

    def connect(self, slot, *_args):
        self.slot = slot

    def emit(self, *args):
        if self.on_emit:
            self.on_emit(*args)
        elif self.slot:
            self.slot(*args)


class _Reader:
    instances = []
    values = (-39.0, -40.0, -42.0)
    abort_on_start = False

    def __init__(self, stop_event):
        self.stop_event = stop_event
        self.value_signal = _Signal()
        self.last_value = None
        self.running = False
        self.started_after_popup = False
        self.start_count = 0
        self.__class__.instances.append(self)

    def start(self):
        self.start_count += 1
        self.running = True
        self.started_after_popup = _screen_state["popup_ready"]
        _screen_state["events"].append("reader-start")
        _session_state["display"].Unit = "dBrA"
        for value in self.values:
            self.last_value = value
            self.value_signal.emit(value)
        if self.abort_on_start:
            _screen_state["abort_event"].set()
        else:
            _screen_state["operator_event"].set()
        self.running = False

    def wait(self, *_args):
        self.stop_event.set()
        return True

    def isRunning(self):
        return self.running


_screen_state = {}
_session_state = {}


@contextmanager
def _published_session(session):
    previous = apx_analyzer.get_apx()
    apx_analyzer.set_apx(session)
    try:
        yield
    finally:
        apx_analyzer.set_apx(previous)


class DbRaPopupLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _screen(self, screen_type=full_test_screen.FullTestScreen):
        operator_event = threading.Event()
        outputs = []
        events = []
        abort_event = threading.Event()
        state = {
            "popup_ready": False, "events": events,
            "operator_event": operator_event, "abort_event": abort_event,
        }

        def show_popup(_title, _message, _image, ready_state):
            state["events"].append("popup-created")
            state["popup_ready"] = True
            _screen_state["popup_ready"] = True
            ready_state["popup_ready"] = True
            ready_state["event"].set()

        screen = SimpleNamespace(
            _dbra_popup_request_signal=_Signal(show_popup),
            update_popup_signal=SimpleNamespace(emit=outputs.append),
            operator_event=operator_event,
            abort_event=abort_event,
            _inspection_pause=None,
            inspection_checkpoint=MagicMock(),
        )
        screen._update_dbra_popup_value = MethodType(
            screen_type._update_dbra_popup_value, screen,
        )
        _screen_state.clear()
        _screen_state.update(state)
        return screen, outputs, events

    def _fake_session(self):
        display = SimpleNamespace(Unit="Vrms")
        generator = SimpleNamespace(On=True)
        meters = SimpleNamespace(GetDisplaySettings=lambda _index: display)
        session = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
            BenchMode=SimpleNamespace(
                Meters=meters,
                Generator=generator,
            )
        )
        _session_state.clear()
        _session_state.update(display=display, generator=generator)
        return session

    def test_popup_is_created_before_repeated_dbra_values_are_sent_and_threshold_is_unchanged(self):
        screen, outputs, events = self._screen()
        session = self._fake_session()
        _Reader.instances.clear()

        with _published_session(session), \
             patch.object(apx_analyzer, "autoset_oscilloscope",
                          side_effect=lambda _screen: events.append("autoset")), \
             patch.object(apx_analyzer, "DBRAReaderThread", _Reader), \
             patch.object(apx_analyzer.time, "sleep"):
            result = apx_analyzer.monitor_dbra_until_ok(screen)

        self.assertEqual(events, ["autoset", "popup-created", "reader-start"])
        self.assertTrue(_Reader.instances[0].started_after_popup)
        self.assertEqual(len(outputs), 3)
        self.assertIn("DBRA value: -39.00 dBrA", outputs[0])
        self.assertIn("color:red", outputs[0])
        self.assertIn("DBRA value: -40.00 dBrA", outputs[1])
        self.assertIn("color:green", outputs[1])
        self.assertIn("DBRA value: -42.00 dBrA", outputs[2])
        self.assertEqual(result, {"value": -42.0, "result": "PASS"})
        self.assertEqual(session.BenchMode.Meters.GetDisplaySettings(0).Unit, "Vrms")
        self.assertFalse(session.BenchMode.Generator.On)
        self.assertTrue(_Reader.instances[0].stop_event.is_set())

    def test_exact_minus_40_passes_and_values_above_threshold_fail(self):
        session = self._fake_session()
        screen, _outputs, _events = self._screen(single_test_interface.SingleTestScreen)

        for reading, expected in ((-40.0, "PASS"), (-39.99, "FAIL")):
            with self.subTest(reading=reading):
                _Reader.values = (reading,)
                _Reader.instances.clear()
                screen, _outputs, _events = self._screen(single_test_interface.SingleTestScreen)
                with _published_session(session), \
                     patch.object(apx_analyzer, "autoset_oscilloscope"), \
                     patch.object(apx_analyzer, "DBRAReaderThread", _Reader), \
                     patch.object(apx_analyzer.time, "sleep"):
                    self.assertEqual(
                        apx_analyzer.monitor_dbra_until_ok(screen)["result"], expected,
                    )

        _Reader.values = (-39.0, -40.0, -42.0)

    def test_reader_reports_apx_read_errors_to_terminal(self):
        session = self._fake_session()
        meters = session.BenchMode.Meters
        meters.GetReadings = MagicMock(side_effect=RuntimeError("mock meter read failure"))
        stop_event = threading.Event()
        reader = apx_analyzer.DBRAReaderThread(stop_event)
        output = StringIO()

        with _published_session(session), redirect_stdout(output):
            reader.start()
            deadline = threading.Event()
            # Allow the test thread to stop the polling worker after one failed read.
            for _ in range(100):
                if meters.GetReadings.called:
                    break
                deadline.wait(0.01)
            stop_event.set()
            self.assertTrue(reader.wait(2000))

        self.assertIn("[DBRA] APx meter read failed", output.getvalue())
        self.assertIn("mock meter read failure", output.getvalue())
        self.assertEqual(session.BenchMode.Meters.GetDisplaySettings(0).Unit, "dBrA")

    def test_abort_before_popup_ready_does_not_start_reader_and_restores_apx(self):
        session = self._fake_session()
        screen, _outputs, events = self._screen()

        def abort_before_ready(_title, _message, _image, _ready_event):
            screen.abort_event.set()

        screen._dbra_popup_request_signal = _Signal(abort_before_ready)
        _Reader.instances.clear()
        with _published_session(session), \
             patch.object(apx_analyzer, "autoset_oscilloscope"), \
             patch.object(apx_analyzer, "DBRAReaderThread", _Reader), \
             patch.object(apx_analyzer.time, "sleep"):
            result = apx_analyzer.monitor_dbra_until_ok(screen)

        self.assertEqual(events, [])
        self.assertEqual(len(_Reader.instances), 1)
        self.assertEqual(_Reader.instances[0].start_count, 0)
        self.assertEqual(result, {"value": None, "result": "FAIL"})
        self.assertEqual(session.BenchMode.Meters.GetDisplaySettings(0).Unit, "Vrms")
        self.assertFalse(session.BenchMode.Generator.On)

    def test_abort_during_live_reading_stops_reader_and_restores_apx(self):
        session = self._fake_session()
        screen, _outputs, _events = self._screen()
        _Reader.instances.clear()
        _Reader.abort_on_start = True
        try:
            with _published_session(session), \
                 patch.object(apx_analyzer, "autoset_oscilloscope"), \
                 patch.object(apx_analyzer, "DBRAReaderThread", _Reader), \
                 patch.object(apx_analyzer.time, "sleep"):
                result = apx_analyzer.monitor_dbra_until_ok(screen)
        finally:
            _Reader.abort_on_start = False

        self.assertEqual(result, {"value": -42.0, "result": "PASS"})
        self.assertTrue(_Reader.instances[0].stop_event.is_set())
        self.assertEqual(session.BenchMode.Meters.GetDisplaySettings(0).Unit, "Vrms")
        self.assertFalse(session.BenchMode.Generator.On)

    def test_screen_popup_handshake_sets_ready_only_after_dynamic_label_exists(self):
        for screen_type in (full_test_screen.FullTestScreen, single_test_interface.SingleTestScreen):
            with self.subTest(screen=screen_type.__name__):
                popup = SimpleNamespace(dynamic_label=object())
                screen = SimpleNamespace(active_popup=None)

                def create_rich_popup(*_args, **_kwargs):
                    screen.active_popup = popup

                screen.show_operator_popup = create_rich_popup
                ready = {"event": threading.Event(), "popup_ready": False, "error": None}
                MethodType(screen_type._show_dbra_monitor_popup, screen)(
                    "DBRA", "watch reading", None, ready,
                )
                self.assertTrue(ready["event"].is_set())
                self.assertTrue(ready["popup_ready"])
                self.assertIs(screen.active_popup, popup)


if __name__ == "__main__":
    unittest.main()
