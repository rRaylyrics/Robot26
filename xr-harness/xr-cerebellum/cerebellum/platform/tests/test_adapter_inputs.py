import sys
from pathlib import Path
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]),
                str(Path(__file__).resolve().parents[2] / "adapter")]
import grpc
from adapter_inputs import InputEdges, AdapterInputClient
from xr_system0.runtime import AdapterRuntime, message
from google.protobuf.empty_pb2 import Empty
from google.protobuf.struct_pb2 import Struct


def sample(seq, pressed, source="judgment", **extra):
    return dict(schema_version=2, sequence=seq, source=source,
                buttons={"takeover": pressed}, axes={"x": 0}, **extra)


def eventually(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


class InputTests(unittest.TestCase):
    def test_held_button_on_start_and_reconnect_never_triggers(self):
        for _ in range(2):
            edges = InputEdges(0)
            self.assertIsNone(edges.consume(sample(1, True)))
            self.assertEqual(edges.consume(sample(2, True))["rising"], set())
            self.assertEqual(edges.consume(sample(3, False))["rising"], set())
            self.assertEqual(edges.consume(sample(4, True))["rising"], {"takeover"})
            self.assertIsNone(edges.consume(sample(3, False)))

    def test_missing_buttons_and_invalid_axis_fail_closed(self):
        edges = InputEdges(0)
        edges.consume(sample(1, False))
        bad = sample(2, True); bad['buttons']['takeover'] = 'yes'
        self.assertIsNone(edges.consume(bad))
        event = sample(3, True); event['axes']['x'] = float('nan')
        self.assertEqual(edges.consume(event)['axes']['x'], 0)

    def test_real_stream_switch_discards_previous_target_and_reestablishes_baseline(self):
        services = []
        runtimes = []
        addresses = []
        for _ in range(2):
            runtime = AdapterRuntime({})
            runtime.manifest['inputs']['available'] = True
            runtime.hub.publish('judgment', {'takeover': False})
            server = grpc.server(ThreadPoolExecutor(max_workers=3))
            server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler('cerebellum.system0.v1.Adapter', {
                'StreamInputs': grpc.unary_stream_rpc_method_handler(runtime.stream_inputs,
                    request_deserializer=Empty.FromString, response_serializer=Struct.SerializeToString)}),))
            port = server.add_insecure_port('127.0.0.1:0'); server.start()
            services.append(server); runtimes.append(runtime); addresses.append(f'127.0.0.1:{port}')
        selection = [0]
        events, neutrals = [], []
        client = AdapterInputClient(lambda: (selection[0], addresses[selection[0]]),
                                    lambda key, event: events.append((key, event)),
                                    lambda *_: None, lambda: neutrals.append(True), 0)
        try:
            eventually(lambda: len(runtimes[0].hub.subscribers) == 1)
            runtimes[0].hub.publish('judgment', {'takeover': True})
            eventually(lambda: len(events) == 1)
            runtimes[1].hub.publish('judgment', {'takeover': True})  # held before switching
            selection[0] = 1
            runtimes[0].hub.publish('judgment', {'takeover': False})
            runtimes[0].hub.publish('judgment', {'takeover': True})
            eventually(lambda: len(runtimes[1].hub.subscribers) == 1)
            self.assertTrue(neutrals)
            runtimes[1].hub.publish('judgment', {'takeover': True})
            eventually(lambda: len(events) == 2)
            self.assertEqual(events[-1][0], 1)
            self.assertEqual(events[-1][1]['rising'], set())
            runtimes[1].hub.publish('judgment', {'takeover': False})
            runtimes[1].hub.publish('judgment', {'takeover': True})
            eventually(lambda: len(events) == 4)
            self.assertEqual(events[-1][1]['rising'], {'takeover'})
        finally:
            client.close()
            for runtime in runtimes: runtime.close()
            for server in services: server.stop(0).wait()

    def test_slow_subscriber_is_disconnected_instead_of_replaying_partial_edges(self):
        runtime = AdapterRuntime({})
        runtime.hub.capacity = 1
        runtime.hub.publish('execution', {'complete': False})
        class Context:
            def is_active(self): return True
            def abort(self, code, details): raise RuntimeError(code.name)
        stream = runtime.hub.stream(Context())
        self.assertTrue(next(stream)['initial'])
        runtime.hub.publish('execution', {'complete': True})
        runtime.hub.publish('execution', {'complete': False})
        with self.assertRaisesRegex(RuntimeError, 'RESOURCE_EXHAUSTED'): next(stream)
        runtime.close()


class PlatformInputMappingTests(unittest.TestCase):
    def test_raw_hardware_controls_are_mapped_only_in_platform(self):
        import server
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': False},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: False),
            _record_physical_button=mock.Mock(), _takeover_button_toggle=mock.Mock(),
            _human_button_action=mock.Mock(), _state_lock=threading.Lock(),
            _takeover={'phase': 'replay'}, _TAKEOVER_REPLAY_DEADZONE=.05,
            _TAKEOVER_REPLAY_AXIS_TIMEOUT_S=.3,
            _TAKEOVER_REPLAY_AXIS_INVERT=False, _takeover_replay_axis_sender_update=mock.Mock())
        event = {'source': input_buttons._INPUT_JUDGMENT_DEVICE,
                 'rising': {'sw2'}, 'buttons': {'sw2': True}, 'axes': {'x': -.4},
                 'timestamp_unix_ms': 1234}
        with mock.patch.object(input_buttons, '_srv', return_value=fake):
            input_buttons._handle_adapter_input('key', event)
        fake._human_button_action.assert_called_once_with('complete', pressed_at_unix_ms=1234)
        fake._takeover_replay_axis_sender_update.assert_called_once_with(-.4)
        fake._takeover_button_toggle.assert_not_called()

    def test_takeover_click_is_queued_without_blocking_the_input_stream(self):
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': False},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: False),
            _record_physical_button=mock.Mock(), _human_button_action=mock.Mock(),
            _state_lock=threading.Lock(), _takeover={'phase': 'idle'})
        event = {'source': input_buttons._INPUT_JUDGMENT_DEVICE,
                 'rising': {'joy_button'}, 'buttons': {'joy_button': True},
                 'axes': {'x': 0., 'y': 0.}, 'timestamp_unix_ms': 1234}
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        queued.assert_called_once_with(1234)
        fake._record_physical_button.assert_called_once_with(
            'takeover', source='judgment')

    def test_replay_accepts_vertical_axis_and_execution_controller(self):
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': False},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: False),
            _record_physical_button=mock.Mock(), _human_button_action=mock.Mock(),
            _state_lock=threading.Lock(), _takeover={'phase': 'replay'},
            _TAKEOVER_REPLAY_DEADZONE=.05, _TAKEOVER_REPLAY_AXIS_TIMEOUT_S=.3,
            _TAKEOVER_REPLAY_AXIS_INVERT=False,
            _takeover_replay_axis_sender_update=mock.Mock())
        event = {'source': input_buttons._INPUT_EXECUTION_DEVICE,
                 'rising': set(), 'buttons': {},
                 'axes': {'x': 0., 'y': -.6}, 'timestamp_unix_ms': 1234}
        input_buttons._replay_axis_samples.clear()
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_INPUT_REPLAY_AXIS', 'auto'):
            input_buttons._handle_adapter_input('key', event)
        fake._takeover_replay_axis_sender_update.assert_called_once_with(-.6)

    def test_desktop_joy_button_aliases_takeover_field(self):
        import server  # noqa: F401 - input_buttons resolves runtime state via server
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': False},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: False),
            _record_physical_button=mock.Mock(), _human_button_action=mock.Mock(),
            _state_lock=threading.Lock(), _takeover={'phase': 'idle'})
        event = {'source': input_buttons._INPUT_JUDGMENT_DEVICE,
                 'rising': {'joy_button'}, 'buttons': {'joy_button': True},
                 'axes': {'x': 0., 'y': 0.}, 'timestamp_unix_ms': 1234}
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        queued.assert_called_once_with(1234)
        fake._record_physical_button.assert_called_once_with(
            'takeover', source='judgment')

    def test_custom_takeover_field_wins_over_same_named_error_binding(self):
        import server  # noqa: F401 - input_buttons resolves runtime state via server
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': False},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: False),
            _record_physical_button=mock.Mock(), _human_button_action=mock.Mock(),
            _state_lock=threading.Lock(), _takeover={'phase': 'idle'})
        event = {'source': input_buttons._INPUT_JUDGMENT_DEVICE,
                 'rising': {'sw1'}, 'buttons': {'sw1': True},
                 'axes': {'x': 0., 'y': 0.}, 'timestamp_unix_ms': 1234}
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_FIELD', 'sw1'), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_ALIASES', {'sw1'}), \
                mock.patch.object(input_buttons, '_ERROR_BUTTON_FIELD', 'sw1'), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        queued.assert_called_once_with(1234)
        fake._record_physical_button.assert_called_once_with(
            'takeover', source='judgment')
        # The same raw edge must not also become the canonical error judgment.
        fake._human_button_action.assert_not_called()

    def test_takeover_collision_keeps_independent_edges_in_the_same_sample(self):
        import server  # noqa: F401
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': False},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: False),
            _record_physical_button=mock.Mock(), _human_button_action=mock.Mock(),
            _state_lock=threading.Lock(), _takeover={'phase': 'idle'})
        event = {'source': input_buttons._INPUT_JUDGMENT_DEVICE,
                 'rising': {'sw1', 'sw2'}, 'buttons': {'sw1': True, 'sw2': True},
                 'axes': {'x': 0., 'y': 0.}, 'timestamp_unix_ms': 1234}
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_FIELD', 'sw1'), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_ALIASES', {'sw1'}), \
                mock.patch.object(input_buttons, '_ERROR_BUTTON_FIELD', 'sw1'), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        queued.assert_called_once_with(1234)
        self.assertEqual(fake._record_physical_button.call_args_list, [
            mock.call('takeover', source='judgment'),
            mock.call('complete', source='judgment'),
        ])
        fake._human_button_action.assert_called_once_with(
            'complete', pressed_at_unix_ms=1234)

    def test_legacy_takeover_raw_field_is_recognized_under_default_mapping(self):
        import server  # noqa: F401
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': False},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: False),
            _record_physical_button=mock.Mock(), _human_button_action=mock.Mock(),
            _state_lock=threading.Lock(), _takeover={'phase': 'idle'})
        event = {'source': input_buttons._INPUT_JUDGMENT_DEVICE,
                 'rising': {'takeover'}, 'buttons': {'takeover': True},
                 'axes': {'x': 0., 'y': 0.}, 'timestamp_unix_ms': 1234}
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_FIELD', 'joy_button'), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_ALIASES',
                                  {'joy_button', 'takeover'}), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        queued.assert_called_once_with(1234)
        fake._record_physical_button.assert_called_once_with(
            'takeover', source='judgment')
        fake._human_button_action.assert_not_called()

    def test_takeover_field_does_not_become_a_dialog_judgment(self):
        import server  # noqa: F401
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': True},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: True),
            _human_dialog_button=mock.Mock(return_value=True),
            _record_physical_button=mock.Mock(), _human_button_action=mock.Mock(),
            _state_lock=threading.Lock(), _takeover={'phase': 'idle'})
        event = {'source': input_buttons._INPUT_JUDGMENT_DEVICE,
                 'rising': {'sw1'}, 'buttons': {'sw1': True},
                 'axes': {'x': 0., 'y': 0.}, 'timestamp_unix_ms': 1234}
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_FIELD', 'sw1'), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_ALIASES', {'sw1'}), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        # Modal still swallows takeover; the same raw key must not cancel.
        queued.assert_not_called()
        fake._human_dialog_button.assert_not_called()
        fake._human_button_action.assert_not_called()

        # A different raw edge in the same modal sample still confirms.
        event['rising'] = {'sw1', 'sw2'}
        event['buttons'] = {'sw1': True, 'sw2': True}
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_FIELD', 'sw1'), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_ALIASES', {'sw1'}), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        queued.assert_not_called()
        fake._human_dialog_button.assert_called_once_with('confirm')

        # Execution is a separate device contract: its own SW1=cancel edge is
        # not reserved by the judgment handle's takeover mapping.
        fake._human_dialog_button.reset_mock()
        event['source'] = input_buttons._INPUT_EXECUTION_DEVICE
        event['rising'] = {'sw1'}
        event['buttons'] = {'sw1': True}
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_FIELD', 'sw1'), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_ALIASES', {'sw1'}), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        queued.assert_not_called()
        fake._human_dialog_button.assert_called_once_with('cancel')

    def test_takeover_priority_still_runs_the_replay_axis_path(self):
        import server  # noqa: F401
        from domains import input_buttons
        from types import SimpleNamespace
        fake = SimpleNamespace(_SYSTEM0_INPUT_LOCK=threading.Lock(),
            _adapter_input_target=lambda: ('key', 'fake'),
            _human_dialog_lock=threading.Lock(), _human_dialog={'open': False},
            human_interaction=SimpleNamespace(joystick_dialog_swallows=lambda *args: False),
            _record_physical_button=mock.Mock(), _human_button_action=mock.Mock(),
            _state_lock=threading.Lock(), _takeover={'phase': 'replay'},
            _TAKEOVER_REPLAY_DEADZONE=.05, _TAKEOVER_REPLAY_AXIS_TIMEOUT_S=.3,
            _TAKEOVER_REPLAY_AXIS_INVERT=False,
            _takeover_replay_axis_sender_update=mock.Mock())
        event = {'source': input_buttons._INPUT_JUDGMENT_DEVICE,
                 'rising': {'sw1'}, 'buttons': {'sw1': True},
                 'axes': {'x': -.4, 'y': 0.}, 'timestamp_unix_ms': 1234}
        input_buttons._replay_axis_samples.clear()
        with mock.patch.object(input_buttons, '_srv', return_value=fake), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_FIELD', 'sw1'), \
                mock.patch.object(input_buttons, '_TAKEOVER_BUTTON_ALIASES', {'sw1'}), \
                mock.patch.object(input_buttons, '_INPUT_REPLAY_AXIS', 'auto'), \
                mock.patch.object(input_buttons, '_queue_takeover_button_toggle') as queued:
            input_buttons._handle_adapter_input('key', event)
        queued.assert_called_once_with(1234)
        fake._human_button_action.assert_not_called()
        # Pressing the takeover key zeroes the replay axis, but the replay
        # sender still runs; takeover priority does not skip replay handling.
        fake._takeover_replay_axis_sender_update.assert_called_once_with(0.0)

    def test_no_rising_edge_does_not_build_the_alias_table(self):
        from domains import input_buttons
        bindings = {'takeover': 'joy_button', 'complete': 'sw2',
                    'error': 'sw1', 'mistake': 'sw3',
                    'confirm': 'sw2', 'cancel': 'sw1'}
        with mock.patch.object(input_buttons, '_srv') as srv:
            self.assertEqual(
                input_buttons._resolved_judgment_actions(set(), bindings), {})
        srv.assert_not_called()
