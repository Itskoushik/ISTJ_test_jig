"""Mock-only coverage for safe DMM discovery and validation paths."""

import unittest
from unittest.mock import MagicMock, call, patch

from core.dmm_discovery import _validate_rigol_dmm, discover_dmm
from devices.visa_auto_detector import scan_all_instruments


class DmmConnectionValidationTests(unittest.TestCase):
    def test_self_test_refresh_validator_can_clear_status_before_idn(self):
        candidate = MagicMock()
        candidate.query.side_effect = [
            "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
            "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0",
        ]

        valid, _message = _validate_rigol_dmm(
            candidate, "USB0::0x1AB1::0x0C94::SERIAL::INSTR",
            clear_status=True,
        )

        self.assertTrue(valid)
        self.assertEqual(candidate.mock_calls, [
            call.write("*CLS"),
            call.query("*IDN?"),
            call.query("*IDN?"),
        ])

    def test_shared_discovery_does_not_write_dmm_commands_before_identification(self):
        manager = MagicMock()
        manager.list_resources.return_value = (
            "USB0::0x1AB1::0x0C94::SERIAL::INSTR",
        )
        candidate = MagicMock()
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"
        manager.open_resource.return_value = candidate
        logs = []

        with patch("core.dmm_discovery.pyvisa.ResourceManager", return_value=manager):
            valid, message, found = discover_dmm(log_fn=logs.append)

        self.assertTrue(valid)
        self.assertIn("Rigol DMM detected", message)
        self.assertIs(found, candidate)
        candidate.write.assert_not_called()
        self.assertEqual(candidate.query.call_args_list, [call("*IDN?"), call("*IDN?")])

    def test_connection_screen_identifies_dm3068_without_clearing_status(self):
        manager = MagicMock()
        manager.list_resources.return_value = (
            "USB0::0x1AB1::0x0C94::SERIAL::INSTR",
        )
        candidate = MagicMock()
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"
        manager.open_resource.return_value = candidate

        with patch("devices.visa_auto_detector.pyvisa.ResourceManager", return_value=manager):
            found = scan_all_instruments(lambda *_args: None)

        self.assertIs(found["dmm"], candidate)
        candidate.write.assert_not_called()
        candidate.query.assert_called_once_with("*IDN?")

    def test_connection_screen_accepts_dmm_when_clear_status_would_fail(self):
        manager = MagicMock()
        resource = "USB0::0x1AB1::0x0C94::SERIAL::INSTR"
        manager.list_resources.return_value = (resource,)
        candidate = MagicMock()
        candidate.write.side_effect = OSError("VI_ERROR_IO during *CLS")
        candidate.query.return_value = "RIGOL TECHNOLOGIES,DM3068,SERIAL,1.0"
        manager.open_resource.return_value = candidate
        logs = []

        with patch("devices.visa_auto_detector.pyvisa.ResourceManager", return_value=manager):
            found = scan_all_instruments(lambda *args: logs.append(args))

        self.assertIs(found["dmm"], candidate)
        candidate.write.assert_not_called()
        candidate.query.assert_called_once_with("*IDN?")
        self.assertFalse(any("*CLS failed" in args[0] for args in logs))

    def test_connection_scan_never_opens_psu_resources(self):
        manager = MagicMock()
        manager.list_resources.return_value = (
            "USB0::0x1AB1::0x0E11::PSU::INSTR",
        )
        with patch("devices.visa_auto_detector.pyvisa.ResourceManager", return_value=manager):
            found = scan_all_instruments(lambda *_args: None)

        self.assertIsNone(found["power"])
        manager.open_resource.assert_not_called()


if __name__ == "__main__":
    unittest.main()
