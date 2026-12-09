"""Hardware-free regressions for STM32 readiness-probe handle ownership."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import stm32_commands
from core.stm32_commands import STM32RelayController as Controller


class STM32ReadinessProbeTests(unittest.TestCase):
    def setUp(self):
        self.original = (
            Controller._cached_port, Controller._default_state_conn,
            Controller._last_sync_error, Controller._last_sync_rx_empty,
        )
        self._session_registry = Controller._session_registry
        Controller.register_session_registry(None)
        Controller._cached_port = "COM41"

    def tearDown(self):
        (Controller._cached_port, Controller._default_state_conn,
         Controller._last_sync_error, Controller._last_sync_rx_empty) = self.original
        Controller.register_session_registry(self._session_registry)

    def _valid_info_frame(self):
        payload = [0x02, 0x07, 0x02, 0xBB, 0xB1, 0x03, 0x0D]
        return bytes([0x02, 0x07, 0x02, 0xBB, 0xB1,
                      Controller.crc8(payload), 0x03, 0x0D])

    def _cached_serial(self):
        return SimpleNamespace(
            is_open=True, port="COM41", reset_input_buffer=MagicMock(),
            write=MagicMock(), close=MagicMock(),
        )

    def test_startup_scans_then_sends_only_sync_on_one_authoritative_handle(self):
        serial = self._cached_serial()
        serial.port = "COM77"
        writes = []
        serial.write.side_effect = lambda data: writes.append(bytes(data))
        sync_payload = [0x02, 0x35, 0x02, 0xFF, 0x01, 0x03, 0x0D]
        sync = bytes([0x02, 0x35, 0x02, 0xFF, 0x01,
                      Controller.crc8(sync_payload), 0x03, 0x0D])
        ports = [SimpleNamespace(device="COM77", description="STM32 Virtual COM", vid=0x0483)]
        old_conn, old_port = Controller._default_state_conn, Controller._cached_port
        Controller._default_state_conn = None
        Controller._cached_port = None
        try:
            with patch.object(Controller, "_get_stm32_ports", return_value=ports) as scan, \
                 patch.object(stm32_commands.serial, "Serial", return_value=serial) as open_serial, \
                 patch.object(Controller, "_read_exact_frame", return_value=sync), \
                 patch.object(stm32_commands.time, "sleep"):
                result = Controller.prepare_and_sync(max_attempts=1, delay=0)
            self.assertEqual(result, "SYNC_CONFIRMED")
            scan.assert_called_once()
            open_serial.assert_called_once_with("COM77", Controller.BAUDRATE, timeout=0.05)
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0], bytes([0x02, 0x35, 0x02, 0xFF, 0x00, 0x98, 0x03, 0x0D]))
            self.assertIs(Controller._default_state_conn, serial)
            self.assertEqual(Controller._cached_port, "COM77")
        finally:
            Controller._default_state_conn, Controller._cached_port = old_conn, old_port

    def test_invalid_sync_response_fails_without_identity_probe(self):
        serial = self._cached_serial()
        serial.port = "COM78"
        writes = []
        serial.write.side_effect = lambda data: writes.append(bytes(data))
        invalid = b"\x02\x07\x02\xbb\x00\x00\x03\x0d"
        ports = [SimpleNamespace(device="COM78", description="STM32 Virtual COM", vid=0x0483)]
        old_conn, old_port = Controller._default_state_conn, Controller._cached_port
        Controller._default_state_conn = None
        Controller._cached_port = None
        try:
            with patch.object(Controller, "_get_stm32_ports", return_value=ports), \
                 patch.object(stm32_commands.serial, "Serial", return_value=serial), \
                 patch.object(Controller, "_read_exact_frame", return_value=invalid), \
                 patch.object(stm32_commands.time, "sleep"):
                result = Controller.prepare_and_sync(max_attempts=1, delay=0)
            self.assertEqual(result, "CONTROLLER_UNAVAILABLE")
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0][3], 0xFF)
            serial.close.assert_called_once()
            self.assertIsNone(Controller._default_state_conn)
            self.assertIsNone(Controller._cached_port)
        finally:
            Controller._default_state_conn, Controller._cached_port = old_conn, old_port

    def test_empty_sync_response_is_failure_not_already_synced(self):
        serial = self._cached_serial()
        serial.port = "COM79"
        writes = []
        serial.write.side_effect = lambda data: writes.append(bytes(data))
        ports = [SimpleNamespace(device="COM79", description="STM32 Virtual COM", vid=0x0483)]
        old_conn, old_port = Controller._default_state_conn, Controller._cached_port
        Controller._default_state_conn = None
        Controller._cached_port = None
        try:
            with patch.object(Controller, "_get_stm32_ports", return_value=ports), \
                 patch.object(stm32_commands.serial, "Serial", return_value=serial), \
                 patch.object(Controller, "_read_exact_frame", return_value=b""), \
                 patch.object(stm32_commands.time, "sleep"):
                result = Controller.prepare_and_sync(max_attempts=1, delay=0)
            self.assertEqual(result, "CONTROLLER_UNAVAILABLE")
            self.assertEqual([payload[3] for payload in writes], [0xFF])
            self.assertIsNone(Controller._default_state_conn)
            self.assertIsNone(Controller._cached_port)
            serial.close.assert_called_once()
        finally:
            Controller._default_state_conn, Controller._cached_port = old_conn, old_port

    def test_already_synced_controller_sync_response_is_accepted_without_unsync(self):
        serial = self._cached_serial()
        serial.port = "COM79"
        writes = []
        serial.write.side_effect = lambda data: writes.append(bytes(data))
        sync_payload = [0x02, 0x35, 0x02, 0xFF, 0x01, 0x03, 0x0D]
        sync_ack = bytes([
            0x02, 0x35, 0x02, 0xFF, 0x01,
            Controller.crc8(sync_payload), 0x03, 0x0D,
        ])
        ports = [SimpleNamespace(device="COM79", description="STM32 Virtual COM", vid=0x0483)]
        old_conn, old_port = Controller._default_state_conn, Controller._cached_port
        Controller._default_state_conn = None
        Controller._cached_port = None
        try:
            with patch.object(Controller, "_get_stm32_ports", return_value=ports), \
                 patch.object(stm32_commands.serial, "Serial", return_value=serial), \
                 patch.object(Controller, "_read_exact_frame", return_value=sync_ack):
                result = Controller.prepare_and_sync(
                    max_attempts=1, delay=0,
                )
            self.assertEqual(result, "SYNC_CONFIRMED")
            self.assertEqual(writes, [
                bytes([0x02, 0x35, 0x02, 0xFF, 0x00, 0x98, 0x03, 0x0D]),
            ])
            self.assertIs(Controller._default_state_conn, serial)
            serial.close.assert_not_called()
        finally:
            Controller._default_state_conn, Controller._cached_port = old_conn, old_port

    def test_expired_no_byte_read_has_same_representation_as_empty_sync_response(self):
        serial = self._cached_serial()
        serial.read = MagicMock(return_value=b"")
        with patch.object(stm32_commands.time, "monotonic", side_effect=[0.0, 0.0, 1.0]), \
             patch.object(stm32_commands.time, "sleep"):
            timed_out_frame = Controller._read_exact_frame(serial, 8)

        self.assertEqual(timed_out_frame, b"")
        serial.read.assert_called_once_with(8)
        # The current protocol/API does not expose whether b'' was an
        # intentional silent response or the receive deadline expiring.

    def test_multiple_candidates_are_checked_until_a_valid_sync_ack(self):
        first = self._cached_serial()
        second = self._cached_serial()
        first.port = "COM77"
        second.port = "COM78"
        ports = [
            SimpleNamespace(device="COM77", description="STM32 Virtual COM", vid=0x0483),
            SimpleNamespace(device="COM78", description="ST-Link", vid=0x0483),
        ]
        good_payload = [0x02, 0x35, 0x02, 0xFF, 0x01, 0x03, 0x0D]
        good_ack = bytes([0x02, 0x35, 0x02, 0xFF, 0x01,
                          Controller.crc8(good_payload), 0x03, 0x0D])
        old_conn, old_port = Controller._default_state_conn, Controller._cached_port
        Controller._default_state_conn = None
        Controller._cached_port = None
        try:
            with patch.object(Controller, "_get_stm32_ports", return_value=ports), \
                 patch.object(stm32_commands.serial, "Serial", side_effect=[first, second]), \
                 patch.object(Controller, "_read_exact_frame", side_effect=[b"bad", good_ack]):
                result = Controller.prepare_and_sync(max_attempts=1, delay=0)
            self.assertEqual(result, "SYNC_CONFIRMED")
            first.write.assert_called_once()
            first.close.assert_called_once()
            second.write.assert_called_once_with(
                bytearray([0x02, 0x35, 0x02, 0xFF, 0x00, 0x98, 0x03, 0x0D])
            )
            second.close.assert_not_called()
            self.assertIs(Controller._default_state_conn, second)
            self.assertEqual(Controller._cached_port, "COM78")
        finally:
            Controller._default_state_conn, Controller._cached_port = old_conn, old_port

    def test_bounded_rescan_waits_for_port_to_enumerate(self):
        serial = self._cached_serial()
        serial.port = "COM79"
        port = SimpleNamespace(device="COM79", description="STM32", vid=0x0483)
        old_conn, old_port = Controller._default_state_conn, Controller._cached_port
        Controller._default_state_conn = None
        Controller._cached_port = None
        sync_payload = [0x02, 0x35, 0x02, 0xFF, 0x01, 0x03, 0x0D]
        sync_ack = bytes([0x02, 0x35, 0x02, 0xFF, 0x01,
                          Controller.crc8(sync_payload), 0x03, 0x0D])
        try:
            with patch.object(Controller, "_get_stm32_ports", side_effect=[[], [port]]) as scan, \
                 patch.object(stm32_commands.serial, "Serial", return_value=serial), \
                 patch.object(Controller, "_read_exact_frame", return_value=sync_ack), \
                 patch.object(stm32_commands.time, "sleep") as wait:
                result = Controller.prepare_and_sync(max_attempts=2, delay=0.25)
            self.assertEqual(result, "SYNC_CONFIRMED")
            self.assertEqual(scan.call_count, 2)
            wait.assert_called_once_with(0.25)
            self.assertIs(Controller._default_state_conn, serial)
        finally:
            Controller._default_state_conn, Controller._cached_port = old_conn, old_port

    def test_stale_cached_serial_is_closed_before_opening_current_candidate(self):
        stale = self._cached_serial()
        stale.is_open = False
        fresh = self._cached_serial()
        fresh.port = "COM80"
        port = SimpleNamespace(device="COM80", description="USB Serial", vid=0x0483)
        old_conn, old_port = Controller._default_state_conn, Controller._cached_port
        Controller._default_state_conn = stale
        Controller._cached_port = "COM41"
        sync_payload = [0x02, 0x35, 0x02, 0xFF, 0x01, 0x03, 0x0D]
        sync_ack = bytes([0x02, 0x35, 0x02, 0xFF, 0x01,
                          Controller.crc8(sync_payload), 0x03, 0x0D])
        try:
            with patch.object(Controller, "_get_stm32_ports", return_value=[port]), \
                 patch.object(stm32_commands.serial, "Serial", return_value=fresh) as open_serial, \
                 patch.object(Controller, "_read_exact_frame", return_value=sync_ack):
                self.assertEqual(Controller.prepare_and_sync(max_attempts=1, delay=0), "SYNC_CONFIRMED")
            stale.close.assert_called_once_with()
            open_serial.assert_called_once_with("COM80", Controller.BAUDRATE, timeout=0.05)
            self.assertIs(Controller._default_state_conn, fresh)
            self.assertEqual(Controller._cached_port, "COM80")
        finally:
            Controller._default_state_conn, Controller._cached_port = old_conn, old_port

    def test_stale_handle_release_failure_does_not_open_a_competing_serial_handle(self):
        stale = self._cached_serial()
        stale.is_open = False
        stale.close.side_effect = OSError("port still owned")
        port = SimpleNamespace(device="COM81", description="STM32", vid=0x0483)
        old_conn, old_port = Controller._default_state_conn, Controller._cached_port
        Controller._default_state_conn = stale
        Controller._cached_port = "COM41"
        try:
            with patch.object(Controller, "_get_stm32_ports", return_value=[port]), \
                 patch.object(stm32_commands.serial, "Serial") as open_serial:
                self.assertEqual(
                    Controller.prepare_and_sync(max_attempts=1, delay=0),
                    "CONTROLLER_UNAVAILABLE",
                )
            open_serial.assert_not_called()
            self.assertIs(Controller._default_state_conn, stale)
        finally:
            Controller._default_state_conn, Controller._cached_port = old_conn, old_port

    def test_valid_info_probe_reuses_cached_open_com_handle(self):
        serial = self._cached_serial()
        Controller._default_state_conn = serial
        with patch.object(Controller, "_read_exact_frame", return_value=self._valid_info_frame()), \
             patch.object(stm32_commands.serial, "Serial") as open_serial:
            self.assertEqual(Controller.get_device_info(), {"ack": True})
        open_serial.assert_not_called()
        serial.write.assert_called_once()
        serial.close.assert_not_called()
        self.assertEqual(Controller._cached_port, "COM41")

    def test_empty_info_response_preserves_cached_handle_and_port(self):
        serial = self._cached_serial()
        Controller._default_state_conn = serial
        with patch.object(Controller, "_read_exact_frame", return_value=b""), \
             patch.object(stm32_commands.serial, "Serial") as open_serial:
            self.assertIsNone(Controller.get_device_info())
        open_serial.assert_not_called()
        serial.close.assert_not_called()
        self.assertIs(Controller._default_state_conn, serial)
        self.assertEqual(Controller._cached_port, "COM41")

    def test_invalid_frame_and_crc_failure_invalidate_cached_handle(self):
        invalid_frames = (
            b"\x02\x07\x02\xbb\xb1\x00\x03\x0d",
            b"\x02\x99\x02\xbb\xb1\x00\x03\x0d",
        )
        for frame in invalid_frames:
            with self.subTest(frame=frame):
                serial = self._cached_serial()
                Controller._cached_port = "COM41"
                Controller._default_state_conn = serial
                with patch.object(Controller, "_read_exact_frame", return_value=frame), \
                     patch.object(Controller, "_get_stm32_ports", return_value=[]), \
                     patch.object(stm32_commands.serial, "Serial", side_effect=OSError("busy")):
                    self.assertIsNone(Controller.get_device_info())
                serial.close.assert_called_once()
                self.assertIsNone(Controller._default_state_conn)
                self.assertIsNone(Controller._cached_port)

    def test_transport_error_invalidates_cached_handle(self):
        serial = self._cached_serial()
        serial.write.side_effect = OSError("device removed")
        Controller._default_state_conn = serial
        with patch.object(Controller, "_get_stm32_ports", return_value=[]), \
             patch.object(stm32_commands.serial, "Serial", side_effect=OSError("not found")):
            self.assertIsNone(Controller.get_device_info())
        serial.close.assert_called_once()
        self.assertIsNone(Controller._default_state_conn)
        self.assertIsNone(Controller._cached_port)


if __name__ == "__main__":
    unittest.main()
