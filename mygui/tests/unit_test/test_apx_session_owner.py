import unittest
import threading
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

from devices import apx_analyzer
from devices.instrument_registry import InstrumentRegistry


class APxSessionOwnerTests(unittest.TestCase):
    def setUp(self):
        self.previous = apx_analyzer.get_apx()
        self.previous_state = apx_analyzer.apx_session_snapshot()
        self.previous_registry = apx_analyzer.APX_SESSION_OWNER._registry
        apx_analyzer.set_apx(None)
        apx_analyzer.APX_SESSION_OWNER.update(
            configuration=None, generator_state=None, frequency=None, level=None,
            requested_generator_state=None, confirmed_generator_state=None,
            operation_required_generator_state=None,
        )

    def tearDown(self):
        apx_analyzer.APX_SESSION_OWNER._registry = None
        apx_analyzer.APX_SESSION_OWNER._state.registry_generation = None
        apx_analyzer.set_apx(self.previous)
        apx_analyzer.APX_SESSION_OWNER._registry = self.previous_registry
        apx_analyzer.APX_SESSION_OWNER._state.registry_generation = self.previous_state.registry_generation
        apx_analyzer.APX_SESSION_OWNER.update(
            configuration=self.previous_state.configuration,
            generator_state=self.previous_state.generator_state,
            requested_generator_state=self.previous_state.requested_generator_state,
            confirmed_generator_state=self.previous_state.confirmed_generator_state,
            operation_required_generator_state=self.previous_state.operation_required_generator_state,
            frequency=self.previous_state.frequency,
            level=self.previous_state.level,
        )

    def test_process_count_detects_audio_precision_vendor_qualified_image_name(self):
        processes = [
            SimpleNamespace(info={
                "name": "AudioPrecision.APx500.exe",
                "exe": r"C:\Program Files\Audio Precision\APx500 9.2\AudioPrecision.APx500.exe",
            }),
            SimpleNamespace(info={
                "name": "AudioPrecision.RealTime.exe",
                "exe": r"C:\Program Files\Audio Precision\APx500 9.2\AudioPrecision.RealTime.exe",
            }),
        ]
        with patch.object(apx_analyzer.os, "name", "nt"), \
             patch("psutil.process_iter", return_value=processes):
            count = apx_analyzer._apx_process_count()

        self.assertEqual(count, 1)
        self.assertIn("audioprecision.apx500.exe", apx_analyzer.APX_LAST_PROCESS_DIAGNOSTIC)

    def test_process_count_fallback_parses_quoted_windows_tasklist_csv(self):
        output = (
            '"AudioPrecision.APx500.exe","1234","Console","1","200,000 K"\n'
            '"python.exe","5678","Console","1","40,000 K"\n'
            '"AudioPrecision.RealTime.exe","9012","Console","1","210,000 K"\n'
        )
        with patch.object(apx_analyzer.os, "name", "nt"), \
             patch("psutil.process_iter", side_effect=ImportError("mock unavailable")), \
             patch.object(apx_analyzer.subprocess, "run", return_value=SimpleNamespace(
                 returncode=0, stdout=output,
             )):
            count = apx_analyzer._apx_process_count()

        self.assertEqual(count, 1)
        self.assertIn("audioprecision.apx500.exe", apx_analyzer.APX_LAST_PROCESS_DIAGNOSTIC)

    def test_publish_and_invalidate_use_one_generation_aware_owner(self):
        session = MagicMock()
        start = apx_analyzer.apx_session_snapshot().generation

        apx_analyzer.set_apx(session)
        published = apx_analyzer.apx_session_snapshot()
        self.assertIs(published.handle, session)
        self.assertTrue(published.valid)
        self.assertEqual(published.generation, start + 1)
        self.assertIs(apx_analyzer.get_apx(), session)

        # Republishing the same handle must not create a false new session.
        apx_analyzer.set_apx(session)
        self.assertEqual(apx_analyzer.apx_session_snapshot().generation, published.generation)

        apx_analyzer.set_apx(None)
        invalidated = apx_analyzer.apx_session_snapshot()
        self.assertIsNone(invalidated.handle)
        self.assertFalse(invalidated.valid)
        self.assertEqual(invalidated.generation, published.generation + 1)

    def test_compatibility_alias_is_adopted_into_the_owner(self):
        legacy_session = MagicMock()
        apx_analyzer.apx = legacy_session

        self.assertIs(apx_analyzer.get_apx(), legacy_session)
        self.assertIs(apx_analyzer.apx_session_snapshot().handle, legacy_session)

    def test_configuration_and_confirmed_generator_state_are_session_metadata(self):
        session = MagicMock()
        apx_analyzer.set_apx(session)
        apx_analyzer.APX_SESSION_OWNER.update(
            configuration="station_box", generator_state="off",
            frequency=1000, level="1 Vrms",
        )

        state = apx_analyzer.apx_session_snapshot()
        self.assertEqual(state.configuration, "station_box")
        self.assertEqual(state.generator_state, "off")
        self.assertEqual(state.frequency, 1000)
        self.assertEqual(state.level, "1 Vrms")

    def test_requested_confirmed_and_operation_required_generator_states_are_distinct(self):
        apx_analyzer.APX_SESSION_OWNER.update(
            requested_generator_state="on",
            confirmed_generator_state=None,
            operation_required_generator_state="on",
        )
        state = apx_analyzer.apx_session_snapshot()
        self.assertEqual(state.requested_generator_state, "on")
        self.assertIsNone(state.confirmed_generator_state)
        self.assertEqual(state.operation_required_generator_state, "on")

    def test_initial_session_publishes_to_the_injected_registry_instance(self):
        registry = InstrumentRegistry()
        apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
        handle = MagicMock()

        apx_analyzer.set_apx(handle)

        published = registry.get("audio_analyzer")
        self.assertIs(apx_analyzer.APX_SESSION_OWNER._registry, registry)
        self.assertTrue(published.connected)
        self.assertIs(published.handle, handle)
        self.assertIs(registry.snapshot()["audio_analyzer"].handle, handle)

    def test_stale_registry_generation_rejects_apx_owner_publication(self):
        registry = InstrumentRegistry()
        apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
        current = MagicMock()
        apx_analyzer.set_apx(current)
        registry.advance_generation("audio_analyzer")
        replacement = MagicMock()

        result = apx_analyzer.set_apx(
            replacement,
            expected_generation=apx_analyzer.apx_session_snapshot().generation,
        )

        self.assertIsNone(result)
        self.assertIs(apx_analyzer.get_apx(), current)
        self.assertIs(registry.get("audio_analyzer").handle, current)

    def test_recovery_boundary_adopts_monitor_disconnect_generation(self):
        registry = InstrumentRegistry()
        apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
        original = MagicMock(name="original APx proxy")
        apx_analyzer.set_apx(original)

        # The owner retires the failed COM proxy, then the monitor's queued
        # disconnect notification advances the same registry once more.
        apx_analyzer.set_apx(None)
        disconnected = registry.get("audio_analyzer")
        registry.mark_disconnected(
            "audio_analyzer", "queued listener disconnect",
            expected_generation=disconnected.generation,
        )
        self.assertEqual(registry.get("audio_analyzer").generation, 3)

        attempt = apx_analyzer.APX_SESSION_OWNER.begin_recovery_attempt()
        self.assertEqual(attempt.owner_generation, apx_analyzer.APX_SESSION_OWNER.snapshot().generation)
        self.assertEqual(attempt.registry_generation, 3)
        replacement = MagicMock(name="replacement APx proxy")
        result = apx_analyzer.APX_SESSION_OWNER.publish(
            replacement,
            expected_generation=attempt.owner_generation,
            recovery_attempt=attempt,
        )

        self.assertIsNotNone(result)
        self.assertIs(apx_analyzer.get_apx(), replacement)
        session = registry.get("audio_analyzer")
        self.assertTrue(session.connected)
        self.assertIs(session.handle, replacement)
        self.assertEqual(apx_analyzer.APX_SESSION_OWNER.snapshot().registry_generation, session.generation)

    def test_successful_apx_connect_publishes_after_expected_2_actual_3_race(self):
        registry = InstrumentRegistry()
        apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
        stale = MagicMock(name="failed APx proxy")
        replacement = MagicMock(name="connected APx proxy")
        replacement.Version.SoftwareVersion = "9.2.0.27"
        replacement.IsDemoMode = False
        apx_analyzer.set_apx(stale)
        apx_analyzer.set_apx(None)  # owner invalidation advances registry to 2
        registry.mark_disconnected(
            "audio_analyzer", "queued monitor disconnect",
            expected_generation=2,
        )  # monitor's genuine event advances it to 3
        self.assertEqual(registry.get("audio_analyzer").generation, 3)

        with patch.object(apx_analyzer, "APX_API_AVAILABLE", True), \
             patch.object(apx_analyzer, "APxOperatingMode", SimpleNamespace(BenchMode=object()), create=True), \
             patch.object(apx_analyzer, "apx_session_health", side_effect=[
                 ("missing", None, None), ("missing", None, None),
                 ("healthy", "9.2.0.27", replacement),
             ]), \
             patch.object(apx_analyzer, "_apx_process_count", return_value=0), \
             patch.object(apx_analyzer, "APx500_Application", return_value=replacement), \
             patch.object(apx_analyzer, "_register_apx_app_closing_handler"), \
             patch.object(apx_analyzer.time, "sleep"):
            ok, handle, reason = apx_analyzer.reconnect_apx_session()

        self.assertTrue(ok, reason)
        self.assertIs(handle, replacement)
        current = registry.get("audio_analyzer")
        self.assertTrue(current.connected)
        self.assertIs(current.handle, replacement)
        self.assertEqual(current.generation, 4)
        owner = apx_analyzer.APX_SESSION_OWNER.snapshot()
        self.assertIs(owner.handle, replacement)
        self.assertEqual(owner.registry_generation, current.generation)

    def test_old_recovery_attempt_cannot_publish_after_new_attempt_starts(self):
        registry = InstrumentRegistry()
        apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
        stale = apx_analyzer.APX_SESSION_OWNER.begin_recovery_attempt()
        current = apx_analyzer.APX_SESSION_OWNER.begin_recovery_attempt()

        self.assertIsNone(apx_analyzer.APX_SESSION_OWNER.publish(
            MagicMock(name="stale APx proxy"), recovery_attempt=stale,
        ))
        replacement = MagicMock(name="current APx proxy")
        self.assertIsNotNone(apx_analyzer.APX_SESSION_OWNER.publish(
            replacement,
            expected_generation=current.owner_generation,
            recovery_attempt=current,
        ))
        self.assertIs(registry.get("audio_analyzer").handle, replacement)

    def test_concurrent_recovery_callers_join_one_inflight_result(self):
        entered = threading.Event()
        joined = threading.Event()
        release = threading.Event()
        shared_handle = MagicMock(name="shared recovery result")
        results = []

        def run_recovery(**_kwargs):
            entered.set()
            release.wait(2.0)
            return True, shared_handle, "mock session ready"

        def diagnostic(message):
            if "event=JOINED_IN_FLIGHT" in message:
                joined.set()

        with patch.object(apx_analyzer, "_reconnect_apx_session_impl", side_effect=run_recovery) as impl, \
             patch.object(apx_analyzer, "_apx_terminal_diagnostic", side_effect=diagnostic):
            first = threading.Thread(target=lambda: results.append(apx_analyzer.reconnect_apx_session()))
            second = threading.Thread(target=lambda: results.append(apx_analyzer.reconnect_apx_session()))
            try:
                first.start()
                self.assertTrue(entered.wait(1.0))
                second.start()
                self.assertTrue(joined.wait(1.0))
            finally:
                release.set()
                first.join(2.0)
                second.join(2.0)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(impl.call_count, 1)
        self.assertEqual(results, [(True, shared_handle, "mock session ready")] * 2)

    def test_app_closing_invalidation_retires_only_current_handle_and_registry_entry(self):
        registry = InstrumentRegistry()
        apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
        handle = MagicMock()
        apx_analyzer.set_apx(handle)
        before = apx_analyzer.apx_session_snapshot().generation

        self.assertTrue(apx_analyzer.APX_SESSION_OWNER.invalidate_current(
            handle, "mock AppClosing",
        ))

        state = apx_analyzer.apx_session_snapshot()
        session = registry.get("audio_analyzer")
        self.assertIsNone(state.handle)
        self.assertFalse(state.valid)
        self.assertEqual(state.generation, before + 1)
        self.assertFalse(session.connected)
        self.assertIsNone(session.handle)
        self.assertEqual(session.last_error, "mock AppClosing")

    def test_republish_refuses_to_replace_a_different_registry_session(self):
        registry = InstrumentRegistry()
        apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
        owned = MagicMock()
        apx_analyzer.set_apx(owned)
        replacement = MagicMock()
        registry.publish("audio_analyzer", replacement, identity="newer owner")

        self.assertIsNone(
            apx_analyzer.APX_SESSION_OWNER.republish_validated_current(owned)
        )
        self.assertIs(registry.get("audio_analyzer").handle, replacement)

    def test_transport_recovery_retires_responsive_proxy_and_publishes_replacement(self):
        registry = InstrumentRegistry()
        apx_analyzer.APX_SESSION_OWNER.bind_registry(registry)
        stale = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="9.2"), IsDemoMode=False,
        )
        replacement = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="9.2"), IsDemoMode=False,
            CreateNewProject=MagicMock(),
        )
        apx_analyzer.set_apx(stale)
        with patch.object(apx_analyzer, "_apx_process_count", return_value=1), \
             patch.object(apx_analyzer, "APx500_Application", return_value=replacement) as create, \
             patch.object(apx_analyzer.time, "sleep"):
            ok, handle, reason = apx_analyzer.reconnect_apx_session(force_refresh=True)

        self.assertTrue(ok, reason)
        self.assertIs(handle, replacement)
        self.assertIs(apx_analyzer.get_apx(), replacement)
        self.assertFalse(registry.get("audio_analyzer").handle is stale)
        self.assertIs(registry.get("audio_analyzer").handle, replacement)
        create.assert_called_once_with()
        replacement.CreateNewProject.assert_not_called()

    def test_existing_proxy_retries_operation_on_recovered_central_handle(self):
        class BrokenGenerator:
            @property
            def On(self):
                raise RuntimeError("SocketException: APx transport disconnected")

        stale = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
            BenchMode=SimpleNamespace(Generator=BrokenGenerator()),
        )
        fresh = SimpleNamespace(
            Version=SimpleNamespace(SoftwareVersion="test"), IsDemoMode=False,
            BenchMode=SimpleNamespace(Generator=SimpleNamespace(On=True)),
        )
        apx_analyzer.set_apx(stale)
        proxy = apx_analyzer.get_apx_api()

        def recover(_error, _operation, _context):
            apx_analyzer.set_apx(fresh)
            return True

        apx_analyzer.register_apx_recovery_handler(recover)
        try:
            self.assertTrue(proxy.BenchMode.Generator.On)
        finally:
            apx_analyzer.register_apx_recovery_handler(None)

        self.assertIs(apx_analyzer.apx_session_snapshot().handle, fresh)
        self.assertIsNot(apx_analyzer.apx_session_snapshot().handle, stale)

if __name__ == "__main__":
    unittest.main()
