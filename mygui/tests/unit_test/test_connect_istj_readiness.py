"""Mock-only tests for Connect ISTJ discovery and CH3 readiness gating."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import stm32_commands
from core.stm32_commands import STM32RelayController
from devices.microcontroller import discover_microcontroller
from workers.connection_worker import ConnectionWorker


class ConnectIstjReadinessTests(unittest.TestCase):
    def setUp(self):
        self.saved = (
            STM32RelayController._cached_port,
            STM32RelayController._default_state_conn,
            STM32RelayController._last_sync_error,
            STM32RelayController._last_sync_rx_empty,
            STM32RelayController._session_registry,
        )
        STM32RelayController._cached_port = None
        STM32RelayController._default_state_conn = None
        STM32RelayController._last_sync_error = ""
        STM32RelayController._last_sync_rx_empty = False
        STM32RelayController._session_registry = None

    def tearDown(self):
        (STM32RelayController._cached_port,
         STM32RelayController._default_state_conn,
         STM32RelayController._last_sync_error,
         STM32RelayController._last_sync_rx_empty,
         STM32RelayController._session_registry) = self.saved

    @staticmethod
    def _ack():
        payload = [0x02, 0x35, 0x02, 0xFF, 0x01, 0x03, 0x0D]
        return bytes([0x02, 0x35, 0x02, 0xFF, 0x01,
                      STM32RelayController.crc8(payload), 0x03, 0x0D])

    @staticmethod
    def _serial(port):
        return SimpleNamespace(
            is_open=True, port=port,
            reset_input_buffer=MagicMock(), write=MagicMock(),
            close=MagicMock(),
        )

    def test_connect_uses_shared_scanner_for_stm32_description_and_reports_exact_port(self):
        controller = self._serial("COM12")
        port = SimpleNamespace(device="COM12", description="STM32 Virtual COM", vid=None)
        logs = []
        with patch.object(stm32_commands.serial.tools.list_ports, "comports", return_value=[port]), \
             patch.object(stm32_commands.serial, "Serial", return_value=controller), \
             patch.object(STM32RelayController, "_read_exact_frame", return_value=self._ack()), \
             patch.object(stm32_commands.time, "sleep"):
            self.assertTrue(discover_microcontroller(lambda msg, err: logs.append((msg, err))))

        self.assertEqual(STM32RelayController._cached_port, "COM12")
        self.assertTrue(any("Port        : COM12" in msg for msg, _ in logs))
        expected_details = (
            "  Manufacturer: Zing Technologies",
            "  Model       : ISTJ",
            "  Serial No   : 71601-01",
            "  Firmware    : 00.01.01",
            "  Baud Rate   : 115200",
        )
        for detail in expected_details:
            self.assertIn((detail, False), logs)
        controller.write.assert_called_once()

    def test_reports_candidate_that_actually_synchronized_not_first_candidate(self):
        first, second = self._serial("COM11"), self._serial("COM12")
        ports = [
            SimpleNamespace(device="COM11", description="STM32", vid=0x0483),
            SimpleNamespace(device="COM12", description="ST-Link", vid=0x0483),
        ]
        logs = []
        with patch.object(STM32RelayController, "_get_stm32_ports", return_value=ports), \
             patch.object(stm32_commands.serial, "Serial", side_effect=[first, second]), \
             patch.object(STM32RelayController, "_read_exact_frame",
                          side_effect=[b"bad", self._ack()]):
            self.assertTrue(discover_microcontroller(lambda msg, err: logs.append((msg, err))))

        self.assertTrue(any("Port        : COM12" in msg for msg, _ in logs))
        self.assertFalse(any("Port        : COM11" in msg for msg, _ in logs))
        first.close.assert_called_once_with()
        second.close.assert_not_called()
        self.assertIs(STM32RelayController._default_state_conn, second)

    def test_fixed_identity_is_independent_of_successful_com_port(self):
        expected_identity = (
            "  Manufacturer: Zing Technologies",
            "  Model       : ISTJ",
            "  Serial No   : 71601-01",
            "  Firmware    : 00.01.01",
            "  Baud Rate   : 115200",
        )
        for successful_port in ("COM22", "COM37"):
            with self.subTest(successful_port=successful_port):
                controller = self._serial(successful_port)
                candidate = SimpleNamespace(
                    device=successful_port,
                    description="STM32 Virtual COM",
                    vid=0x0483,
                )
                logs = []
                with patch.object(STM32RelayController, "_get_stm32_ports",
                                  return_value=[candidate]), \
                     patch.object(stm32_commands.serial, "Serial",
                                  return_value=controller), \
                     patch.object(STM32RelayController, "_read_exact_frame",
                                  return_value=self._ack()):
                    self.assertTrue(
                        discover_microcontroller(lambda msg, err: logs.append((msg, err)))
                    )

                self.assertTrue(any(
                    msg == f"  Port        : {successful_port}" for msg, _ in logs
                ))
                for detail in expected_identity:
                    self.assertIn((detail, False), logs)


    def test_shared_discovery_retries_when_first_enumeration_is_empty(self):
        controller = self._serial("COM12")
        port = SimpleNamespace(device="COM12", description="STM32 Virtual COM", vid=0x0483)
        logs = []
        with patch.object(STM32RelayController, "_get_stm32_ports",
                          side_effect=[[], [port]]) as scan, \
             patch.object(stm32_commands.serial, "Serial", return_value=controller), \
             patch.object(STM32RelayController, "_read_exact_frame", return_value=self._ack()), \
             patch.object(stm32_commands.time, "sleep") as delay:
            self.assertTrue(discover_microcontroller(lambda msg, err: logs.append((msg, err))))

        self.assertEqual(scan.call_count, 2)
        delay.assert_called_once_with(1.0)
        controller.write.assert_called_once()
        self.assertTrue(any("Port        : COM12" in msg for msg, _ in logs))

    def test_empty_sync_is_reported_as_failure_not_connected(self):
        controller = self._serial("COM42")
        port = SimpleNamespace(device="COM42", description="STM32", vid=0x0483)
        logs = []
        with patch.object(STM32RelayController, "_get_stm32_ports", return_value=[port]), \
             patch.object(stm32_commands.serial, "Serial", return_value=controller), \
             patch.object(STM32RelayController, "_read_exact_frame", return_value=b""), \
             patch.object(stm32_commands.time, "sleep"):
            self.assertFalse(discover_microcontroller(lambda msg, err: logs.append((msg, err))))

        self.assertTrue(any(error and "synchronization failed" in msg for msg, error in logs))
        self.assertFalse(any("connected successfully" in msg for msg, _ in logs))
        self.assertEqual(controller.close.call_count, 10)

    def test_invalid_sync_fails_connect_without_claiming_success(self):
        controller = self._serial("COM42")
        port = SimpleNamespace(device="COM42", description="STM32", vid=0x0483)
        logs = []
        with patch.object(STM32RelayController, "_get_stm32_ports", return_value=[port]), \
             patch.object(stm32_commands.serial, "Serial", return_value=controller), \
             patch.object(STM32RelayController, "_read_exact_frame", return_value=b"bad"), \
             patch.object(stm32_commands.time, "sleep"):
            self.assertFalse(discover_microcontroller(lambda msg, err: logs.append((msg, err))))

        self.assertTrue(any(error and "synchronization failed" in msg for msg, error in logs))
        self.assertFalse(any("connected successfully" in msg for msg, _ in logs))
        self.assertEqual(controller.close.call_count, 10)
        self.assertEqual(controller.write.call_count, 10)

    def test_ch3_failure_prevents_connect_from_starting_istj_discovery(self):
        worker = ConnectionWorker()
        worker.log_signal.connect(lambda *_args: None)
        worker._initialize_psu_ch3 = MagicMock(return_value=False)
        results = []
        worker.connection_complete.connect(results.append)
        devices = {"dmm": None, "oscilloscope": None, "_resource_manager": None}
        with patch("workers.connection_worker.time.sleep"), \
             patch("workers.connection_worker.discover_power_supply",
                   return_value=(True, "USB::PSU", MagicMock())), \
             patch("workers.connection_worker.scan_all_instruments", return_value=devices), \
             patch("workers.connection_worker.connect_apx", return_value=(False, None)), \
             patch("workers.connection_worker.reconnect_apx_session", return_value=(False, None, "mock APx unavailable")), \
             patch("workers.connection_worker.discover_microcontroller") as discover:
            worker.run()

        discover.assert_not_called()
        self.assertFalse(worker.device_status["Microcontroller"])
        self.assertEqual(results, [False])

    def test_ch3_success_precedes_connect_istj_discovery(self):
        worker = ConnectionWorker()
        events = []
        worker.log_signal.connect(lambda message, _error: events.append(message))
        worker._initialize_psu_ch3 = MagicMock(side_effect=lambda _inst: events.append("CH3") or True)
        worker.connection_complete.connect(lambda _success: None)
        devices = {"dmm": None, "oscilloscope": None, "_resource_manager": None}
        with patch("workers.connection_worker.time.sleep"), \
             patch("workers.connection_worker.discover_power_supply",
                   return_value=(True, "USB::PSU", MagicMock())), \
             patch("workers.connection_worker.scan_all_instruments", return_value=devices), \
             patch("workers.connection_worker.connect_apx", return_value=(True, object())), \
             patch("workers.connection_worker.reconnect_apx_session", return_value=(False, None, "mock APx unavailable")), \
             patch("workers.connection_worker.discover_microcontroller",
                   side_effect=lambda _log, **_kwargs: events.append("ISTJ") or True):
            worker.run()

        self.assertLess(events.index("APx launched successfully ✓"),
                        events.index("Audio Analyzer connected ✓"))
        self.assertLess(events.index("Audio Analyzer connected ✓"),
                        events.index("Searching for ISTJ controller…"))
        self.assertLess(events.index("CH3"),
                        events.index("Searching for ISTJ controller…"))

    def test_ch3_setup_uses_channel_specific_commands_without_readback(self):
        worker = ConnectionWorker()
        worker.log_signal.connect(lambda *_args: None)
        psu = MagicMock()
        psu.query.side_effect = AssertionError("connection setup must not query output readback")
        with patch("workers.connection_worker.time.sleep"):
            self.assertTrue(worker._initialize_psu_ch3(psu))
        self.assertEqual(
            [call.args[0] for call in psu.write.call_args_list],
            ["SYST:REM", ":SOUR3:VOLT 5.0", ":SOUR3:CURR 1.0", ":OUTP CH3,ON"],
        )
        psu.query.assert_not_called()
        self.assertNotIn("OUTP ON", [call.args[0] for call in psu.write.call_args_list])


if __name__ == "__main__":
    unittest.main()
