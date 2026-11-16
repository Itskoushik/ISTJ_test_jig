import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.stm32_commands import STM32RelayController
from devices.device_monitor import DeviceMonitor
from devices.instrument_registry import InstrumentRegistry
from screens import full_test_screen, single_test_interface
from tests import box_init


class _Serial:
    def __init__(self, port):
        self.port = port
        self.is_open = True
        self.closed = False

    def close(self):
        self.closed = True
        self.is_open = False


class RelayResetRecoveryRetryTests(unittest.TestCase):
    def setUp(self):
        cls = STM32RelayController
        self.state = (
            cls._cached_port, cls._default_state_conn, cls._active_screen,
            cls._default_progress_cb, cls._last_default_state_error,
            cls._relay_error_active, cls._session_registry,
        )
        self.registry = InstrumentRegistry()
        cls.register_session_registry(self.registry)
        cls._relay_error_active = False

    def tearDown(self):
        cls = STM32RelayController
        (cls._cached_port, cls._default_state_conn, cls._active_screen,
         cls._default_progress_cb, cls._last_default_state_error,
         cls._relay_error_active, cls._session_registry) = self.state

    def _publish(self, handle):
        self.assertTrue(STM32RelayController.publish_validated_connection(
            handle, handle.port,
        ))

    def _run_until_retry(self, new_port, status="SYNC_CONFIRMED", reset_method="set_default_states"):
        cls = STM32RelayController
        old = _Serial("COM4")
        fresh = _Serial(new_port)
        screen = SimpleNamespace(abort_event=threading.Event(), log_signal=SimpleNamespace(emit=MagicMock()))
        self._publish(old)
        cls.register_screen(screen)
        progress = []
        cls.register_default_progress_callback(lambda event, *args: progress.append((event, args)))
        writes = []

        def send(conn, command, state):
            writes.append((conn, command, state))
            # The first five relays fail after their existing per-relay retries.
            return len(writes) > 15

        def rediscover(**kwargs):
            self.assertFalse(cls._bus_lock.locked())
            self.assertTrue(old.closed)
            self.assertIsNone(cls._cached_port)
            self.assertIsNone(cls._default_state_conn)
            cls._default_state_conn = fresh
            # ALREADY_SYNCED must recover its port cache from validated
            # discovery metadata while retaining this freshly opened handle.
            if status != "ALREADY_SYNCED":
                cls._cached_port = new_port
            self._publish(fresh)
            return {"status": status, "port": new_port, "error": ""}

        with patch.object(cls, "_send_on_open_conn", side_effect=send), \
             patch.object(cls, "_prompt_relay_reset_retry_or_abort", return_value="retry"), \
             patch.object(cls, "prepare_and_sync", side_effect=rediscover) as discover, \
             patch.object(cls, "get_device_info") as device_info, \
             patch("core.stm32_commands.time.sleep"):
            result = getattr(cls, reset_method)()

        return result, old, fresh, progress, writes, discover, cls._cached_port, device_info

    def test_retry_rediscovers_and_restarts_full_sweep_on_same_or_different_com_port(self):
        for new_port in ("COM4", "COM9"):
            with self.subTest(new_port=new_port):
                result, old, fresh, progress, writes, discover, cached_port, device_info = self._run_until_retry(new_port)
                self.assertTrue(result)
                self.assertTrue(old.closed)
                discover.assert_called_once()
                starts = [i for i, item in enumerate(progress) if item[0] == "start"]
                self.assertEqual(len(starts), 2)
                restarted_names = [
                    args[2] for event, args in progress[starts[1] + 1:]
                    if event == "relay_start"
                ]
                self.assertEqual(len(restarted_names), 84)
                self.assertEqual(restarted_names[0], "J29")
                self.assertEqual(restarted_names[-1], "S22")
                self.assertEqual(len(writes) - 15, 84)
                self.assertTrue(all(conn is fresh for conn, _, _ in writes[15:]))
                self.assertEqual(progress[-1][0], "end")
                self.assertEqual(progress[-1][1], ([],))
                self.assertEqual(cached_port, new_port)
                session = self.registry.get("istj")
                self.assertTrue(session.connected)
                self.assertIs(session.handle, fresh)
                self.assertEqual(session.resource_name, new_port)
                self.assertIs(STM32RelayController._default_state_conn, session.handle)
                self.assertEqual(STM32RelayController._cached_port, session.resource_name)
                device_info.assert_not_called()

    def test_already_synced_is_accepted_without_an_extra_device_info_exchange(self):
        result, old, fresh, progress, writes, discover, cached_port, device_info = self._run_until_retry(
            "COM12", status="ALREADY_SYNCED",
        )
        self.assertTrue(result)
        self.assertEqual(cached_port, "COM12")
        session = STM32RelayController._session_registry.get("istj")
        self.assertTrue(session.connected)
        self.assertIs(session.handle, fresh)
        self.assertIs(STM32RelayController._default_state_conn, session.handle)
        self.assertEqual(STM32RelayController._cached_port, session.resource_name)
        self.assertTrue(all(conn is fresh for conn, _, _ in writes[15:]))
        self.assertEqual(progress[[i for i, item in enumerate(progress) if item[0] == "start"][1] + 1][1][2], "J29")
        device_info.assert_not_called()

    def test_junction_box_reset_uses_same_already_synced_recovery_and_restarts_first_relay(self):
        result, old, fresh, progress, writes, discover, cached_port, device_info = self._run_until_retry(
            "COM13", status="ALREADY_SYNCED", reset_method="set_default_states_jb",
        )
        self.assertTrue(result)
        starts = [i for i, item in enumerate(progress) if item[0] == "start"]
        restarted_names = [
            args[2] for event, args in progress[starts[1] + 1:] if event == "relay_start"
        ]
        self.assertEqual(restarted_names[0], "J26")
        self.assertTrue(all(conn is fresh for conn, _, _ in writes[15:]))
        self.assertEqual(cached_port, "COM13")
        device_info.assert_not_called()

    def test_retry_with_unavailable_controller_fails_without_reusing_stale_handle(self):
        cls = STM32RelayController
        old = _Serial("COM4")
        screen = SimpleNamespace(abort_event=threading.Event(), log_signal=SimpleNamespace(emit=MagicMock()))
        self._publish(old)
        cls.register_screen(screen)
        starts = []
        cls.register_default_progress_callback(lambda event, *args: starts.append(event))
        with patch.object(cls, "_send_on_open_conn", return_value=False), \
             patch.object(cls, "_prompt_relay_reset_retry_or_abort", return_value="retry") as prompt, \
             patch.object(cls, "prepare_and_sync", return_value={
                 "status": "CONTROLLER_UNAVAILABLE", "port": None, "error": "No COM device"
             }) as discover, \
             patch("core.stm32_commands.time.sleep"):
            self.assertFalse(cls.set_default_states())
        self.assertTrue(old.closed)
        self.assertEqual(discover.call_count, cls.MAX_DEFAULT_RESET_RECONNECT_RETRIES)
        self.assertEqual(prompt.call_count, cls.MAX_DEFAULT_RESET_RECONNECT_RETRIES + 1)
        self.assertEqual(starts.count("start"), 1)
        self.assertEqual(cls._cached_port, None)
        self.assertEqual(cls._default_state_conn, None)

    def test_already_synced_without_open_connection_is_a_real_recovery_failure(self):
        cls = STM32RelayController
        stale = _Serial("COM13")
        self._publish(stale)
        cls._cached_port = "COM14"
        with patch.object(cls, "prepare_and_sync", return_value={
            "status": "ALREADY_SYNCED", "port": "COM14", "error": ""
        }) as prepare, patch.object(cls, "get_device_info") as device_info:
            self.assertFalse(cls._rediscover_for_default_reset_retry())
        self.assertIn("ALREADY_SYNCED", cls._last_default_state_error)
        self.assertTrue(stale.closed)
        prepare.assert_called_once()
        device_info.assert_not_called()
        self.assertIsNone(cls._default_state_conn)
        self.assertIsNone(cls._cached_port)

    def test_invalid_relay_ack_after_already_synced_still_fails_normal_sweep(self):
        cls = STM32RelayController
        old = _Serial("COM4")
        fresh = _Serial("COM14")
        screen = SimpleNamespace(abort_event=threading.Event(), abort_test_internal=MagicMock(),
                                 log_signal=SimpleNamespace(emit=MagicMock()))
        self._publish(old)
        cls.register_screen(screen)
        writes = []
        def invalid_ack(conn, command, state):
            writes.append((conn, command, state))
            return False
        def rediscover(**kwargs):
            cls._default_state_conn, cls._cached_port = fresh, "COM14"
            self._publish(fresh)
            return {"status": "ALREADY_SYNCED", "port": "COM14", "error": ""}
        with patch.object(cls, "_send_on_open_conn", side_effect=invalid_ack), \
             patch.object(cls, "_prompt_relay_reset_retry_or_abort", side_effect=["retry", "abort"]), \
             patch.object(cls, "prepare_and_sync", side_effect=rediscover), \
             patch.object(cls, "get_device_info") as device_info, \
             patch("core.stm32_commands.time.sleep"):
            with self.assertRaisesRegex(Exception, "TEST_ABORTED_BY_USER"):
                cls.set_default_states()
        self.assertTrue(writes)
        self.assertTrue(all(conn is fresh for conn, _, _ in writes[15:]))
        device_info.assert_not_called()

    def test_failed_reconnection_shows_retry_abort_popup_again(self):
        cls = STM32RelayController
        old = _Serial("COM4")
        screen = SimpleNamespace(abort_event=threading.Event(), abort_test_internal=MagicMock(),
                                 log_signal=SimpleNamespace(emit=MagicMock()))
        self._publish(old)
        cls.register_screen(screen)
        with patch.object(cls, "_send_on_open_conn", return_value=False), \
             patch.object(cls, "_prompt_relay_reset_retry_or_abort",
                          side_effect=["retry", "abort"]) as prompt, \
             patch.object(cls, "prepare_and_sync", return_value={
                 "status": "CONTROLLER_UNAVAILABLE", "port": None, "error": "No COM device"
             }), patch("core.stm32_commands.time.sleep"):
            with self.assertRaisesRegex(Exception, "TEST_ABORTED_BY_USER"):
                cls.set_default_states()
        self.assertEqual(prompt.call_count, 2)
        screen.abort_test_internal.assert_called_once_with(reset_relays=False)

    def test_repeated_retry_choices_are_bounded(self):
        cls = STM32RelayController
        old = _Serial("COM4")
        screen = SimpleNamespace(abort_event=threading.Event(), log_signal=SimpleNamespace(emit=MagicMock()))
        self._publish(old)
        cls.register_screen(screen)
        fresh_handles = []

        def prepare(**kwargs):
            fresh = _Serial(f"COM{len(fresh_handles) + 5}")
            fresh_handles.append(fresh)
            cls._cached_port, cls._default_state_conn = fresh.port, fresh
            self._publish(fresh)
            return {"status": "SYNC_CONFIRMED", "port": fresh.port, "error": ""}

        with patch.object(cls, "_send_on_open_conn", return_value=False), \
             patch.object(cls, "_prompt_relay_reset_retry_or_abort", return_value="retry") as prompt, \
             patch.object(cls, "prepare_and_sync", side_effect=prepare), \
             patch("core.stm32_commands.time.sleep"):
            self.assertFalse(cls.set_default_states())
        self.assertEqual(prompt.call_count, cls.MAX_DEFAULT_RESET_RECONNECT_RETRIES + 1)
        self.assertEqual(len(fresh_handles), cls.MAX_DEFAULT_RESET_RECONNECT_RETRIES)
        self.assertTrue(screen.abort_event.is_set())
        self.assertTrue(all(handle.closed for handle in fresh_handles))

    def test_abort_choice_stops_reset_and_releases_stale_connection(self):
        cls = STM32RelayController
        old = _Serial("COM4")
        screen = SimpleNamespace(abort_event=threading.Event(), abort_test_internal=MagicMock(),
                                 log_signal=SimpleNamespace(emit=MagicMock()))
        self._publish(old)
        cls.register_screen(screen)
        with patch.object(cls, "_send_on_open_conn", return_value=False), \
             patch.object(cls, "_prompt_relay_reset_retry_or_abort",
                          side_effect=lambda _names: (screen.abort_event.set() or "abort")), \
             patch("core.stm32_commands.time.sleep"):
            with self.assertRaisesRegex(Exception, "TEST_ABORTED_BY_USER"):
                cls.set_default_states()
        self.assertTrue(old.closed)
        self.assertTrue(screen.abort_event.is_set())
        screen.abort_test_internal.assert_called_once_with(reset_relays=False)

    def test_central_close_invalidates_registry_and_legacy_mirrors_once(self):
        cls = STM32RelayController
        handle = _Serial("COM21")
        self.assertTrue(cls.publish_validated_connection(handle, "COM21"))
        session = self.registry.get("istj")
        self.assertTrue(session.connected)
        self.assertIs(session.handle, handle)
        self.assertEqual(session.resource_name, "COM21")

        self.assertTrue(cls.close_published_connection("test shutdown"))
        self.assertTrue(handle.closed)
        self.assertFalse(self.registry.get("istj").connected)
        self.assertIsNone(self.registry.get("istj").handle)
        self.assertIsNone(cls._default_state_conn)
        self.assertIsNone(cls._cached_port)

    def test_stale_connection_cannot_replace_newer_central_session(self):
        cls = STM32RelayController
        old = _Serial("COM22")
        new = _Serial("COM23")
        self.assertTrue(cls.publish_validated_connection(old, "COM22"))
        generation = self.registry.get("istj").generation
        self.assertTrue(cls.publish_validated_connection(new, "COM23"))
        self.assertFalse(cls.publish_validated_connection(
            old, "COM22", expected_generation=generation,
        ))
        self.assertIs(self.registry.get("istj").handle, new)
        self.assertIs(cls._default_state_conn, new)
        self.assertEqual(cls._cached_port, "COM23")

    def test_device_monitor_reuses_the_central_handle_without_opening_another_port(self):
        handle = _Serial("COM24")
        self.assertTrue(STM32RelayController.publish_validated_connection(handle, "COM24"))
        monitor = DeviceMonitor(registry=self.registry)
        with patch("core.stm32_commands.serial.Serial",
                   side_effect=AssertionError("duplicate ISTJ serial open")):
            self.assertIs(monitor._open_stm32_serial(), handle)

    def test_failed_mandatory_box_initialization_reset_raises_before_apx_or_psu(self):
        screen = SimpleNamespace(
            log_signal=SimpleNamespace(emit=MagicMock()),
            operator_event=SimpleNamespace(clear=MagicMock(), wait=MagicMock()),
            show_popup_signal=SimpleNamespace(emit=MagicMock()),
            check_abort=MagicMock(),
            test_running=False,
        )
        with patch("tests.box_init.time.sleep"), \
             patch.object(STM32RelayController, "send_with_retry", return_value=False), \
             patch("tests.box_init.configure_apx") as configure:
            with self.assertRaisesRegex(RuntimeError, "Mandatory initial relay reset failed"):
                box_init.run_init_sb(screen)
        configure.assert_not_called()
        self.assertNotIn("COMMENCING TESTS UNDER NORMAL MODE", [
            call.args[0] for call in screen.log_signal.emit.call_args_list
        ])

    def test_single_and_full_initialization_do_not_start_psu_after_reset_failure(self):
        for screen_type, module in (
            (single_test_interface.SingleTestScreen, single_test_interface),
            (full_test_screen.FullTestScreen, full_test_screen),
        ):
            with self.subTest(screen=screen_type.__name__):
                screen = SimpleNamespace(
                    inspection_checkpoint=MagicMock(),
                    is_junction_box_mode=MagicMock(return_value=False),
                    check_abort=MagicMock(),
                )
                with patch.object(module.box_init, "run_init_sb", side_effect=RuntimeError(
                    "Mandatory initial relay reset failed"
                )), patch.object(module, "PSUAutomationThread") as automation:
                    with self.assertRaisesRegex(RuntimeError, "Mandatory initial relay reset failed"):
                        screen_type.run_initialization(screen)
                automation.assert_not_called()

    def test_single_and_full_stby_reset_failures_stop_following_stages(self):
        for screen_type in (single_test_interface.SingleTestScreen,
                            full_test_screen.FullTestScreen):
            with self.subTest(screen=screen_type.__name__):
                logs = []
                screen = SimpleNamespace(
                    log_signal=SimpleNamespace(emit=lambda *args: logs.append(args)),
                    operator_event=SimpleNamespace(clear=MagicMock(), wait=MagicMock()),
                    show_popup_signal=SimpleNamespace(emit=MagicMock()),
                    check_abort=MagicMock(),
                    alhx_combo=SimpleNamespace(currentText=lambda: "ALHX"),
                )
                with patch("core.stm32_commands.time.sleep"), \
                     patch.object(STM32RelayController, "send_with_retry", return_value=False):
                    with self.assertRaisesRegex(RuntimeError, "Mandatory STBY relay reset failed"):
                        screen_type._operator_gate_stby(screen)
                self.assertNotIn("COMMENCING TESTS UNDER STBY MODE", [line[0] for line in logs])


if __name__ == "__main__":
    unittest.main()
