import hashlib
import json
import unittest
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from pcb.config_model import effective_config
from arrival import DEFAULT_CONFIG, load_config
from mission import Mission, Segment, validate
from pcb.mission import MediaActionError, MissionDeps, RunContext
from pcb.recording import segments


class MissionWaypointLimitTest(unittest.TestCase):
    def test_simulation_without_attitude_emits_no_setpoint(self):
        mission = Mission.__new__(Mission)
        mission.flight = Mock()
        mission.flight.attitude.return_value = None
        mission.camera = Mock(requires_attitude=True)
        mission.event = Mock()
        self.assertIsNone(mission.pose({}, {}))
        mission.event.assert_not_called()
        mission.camera.executor.submit.assert_not_called()

    def test_configured_waypoint_limit(self):
        pack = dict(version=1, run_id=str(uuid4()), device_id='SIM1',
                    flight=dict(takeoff=dict(height_m=8, height_ref='HOME_RELATIVE'), finish='LAND'),
                    payload=dict(yaw_ref='TRUE_NORTH', pitch_convention='DOWN_POSITIVE', actions=[]))
        points = [dict(id=f'P{index}', lat=22, lon=108, height_m=8,
                       height_ref='HOME_RELATIVE', speed_mps=2) for index in range(101)]
        for count, limit in ((1, 1), (80, 80), (100, 100)):
            with self.subTest(count=count, limit=limit):
                pack['flight']['points'] = points[:count]
                self.assertEqual(validate(pack, 'SIM1', limit), ({}, {}))
        for count, limit in ((0, 100), (81, 80), (101, 100)):
            with self.subTest(count=count, limit=limit):
                pack['flight']['points'] = points[:count]
                with self.assertRaisesRegex(ValueError, f'航点数量须在 1 至 {limit} 之间'):
                    validate(pack, 'SIM1', limit)


class MissionMediaBoundaryTest(unittest.TestCase):
    def test_single_photo_failure_continues_to_next_waypoint_and_rtl(self):
        points = [
            dict(id='A', aircraft_heading_deg=30, departure_pitch_deg=90, hold_s=0),
            dict(id='B', aircraft_heading_deg=45, departure_pitch_deg=30, hold_s=0),
        ]
        flight, camera, events = Mock(), Mock(), Mock()
        flight.armed.return_value = False
        flight.finish.return_value = 'RTL_LANDED'
        pack = dict(version=2, run_id=str(uuid4()), payload=dict(record=False),
                    flight=dict(takeoff=dict(height_m=8, pitch_deg=30), finish='RTL', points=points))
        deps = MissionDeps(Mock(), Mock(return_value=flight), Mock(open=Mock(return_value=camera)), 1, {})
        context = RunContext(pack, Path('.'), events, {'A': {}, 'B': {}}, {})
        mission = Mission(context, deps)
        mission.target = Mock()
        mission.apply_leg_pose = Mock()
        mission.photo_at = Mock(side_effect=[MediaActionError('快门超时'), None])

        mission.execute()

        self.assertEqual([args.args[0]['id'] for args in mission.target.call_args_list], ['A', 'B'])
        self.assertEqual([args.args[:2] for args in mission.apply_leg_pose.call_args_list], [(30, 30), (90, 45), (30, 45)])
        self.assertIn('MISSED', [args.args[0] for args in events.call_args_list])
        flight.finish.assert_called_once_with('RTL')
        self.assertEqual(events.call_args.args[0], 'SUCCEEDED')


class RecordingManifestTest(unittest.TestCase):
    def test_saved_segment_is_identified_and_recovered_after_restart(self):
        run_id = str(uuid4())
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            attempt = directory / 'recording-000001'
            attempt.mkdir()
            (attempt / 'started').write_text('2026-12-22T00:00:00+00:00', encoding='ascii')
            (attempt / 'segments.csv').write_text('segment_000000.mp4,0.000000,2.200000\n', encoding='ascii')
            contents = b'video segment'
            (attempt / 'segment_000000.mp4').write_bytes(contents)

            first, = segments(directory, run_id)
            self.assertEqual(first['segment_index'], 100000)
            self.assertEqual(first['sha256'], hashlib.sha256(contents).hexdigest())
            self.assertEqual(first['duration_s'], 2.2)
            self.assertEqual((directory / (first['capture_id'] + '.mp4')).read_bytes(), contents)
            self.assertEqual(list(segments(directory, run_id)), [first])


class SegmentDistanceTest(unittest.TestCase):
    def setUp(self):
        self.mission = Mock()
        self.mission.pose.return_value = {'stable': True}
        self.mission.capture.side_effect = self.capture
        self.mission.record_capture.side_effect = lambda photo, context: self.mission.event('PHOTO', **context, **photo)
        self.segment = Segment(self.mission, dict(id='B', lat=0, lon=0),
                               dict(id='C', lat=50 / 111195, lon=0), 10, {})
        self.segment.track(self.position(0, 0))

    @staticmethod
    def position(sample, north):
        return dict(sample=sample, lat=north / 111195, lon=0)

    @staticmethod
    def capture(_context, _pose):
        future = Future()
        future.set_result({})
        return future

    def test_short_window_counts_miss_once_then_recovers(self):
        self.segment.window_pct = 50
        self.mission.pose.return_value = {'stable': False}
        self.segment.advance(self.position(1, 11))
        self.segment.advance(self.position(2, 15.1))
        self.mission.pose.return_value = {'stable': True}
        self.segment.advance(self.position(3, 16))
        self.mission.capture.assert_not_called()
        self.segment.advance(self.position(4, 20.1))
        self.assertEqual(self.mission.capture.call_args.args[0]['distance_m'], 20)
        self.assertEqual([e.args[0] for e in self.mission.event.call_args_list], ['MISSED'])

    def test_crossed_interval_triggers_and_carries_over_extra_distance(self):
        trigger = self.position(2, 10.8)
        self.mission.exposure_position.return_value = trigger
        self.segment.advance(self.position(1, 9.9))
        self.segment.advance(trigger)
        self.segment.advance(trigger)
        self.assertEqual(self.mission.capture.call_count, 1)
        self.assertAlmostEqual(self.mission.event.call_args.kwargs['exposure_distance_m'], 10.8)

        # The aircraft turns back. Its odometer reaches 20.3 m although it is 1.3 m from B.
        self.segment.advance(self.position(3, 1.3))
        self.segment.close()
        self.assertEqual([call.args[0]['distance_m'] for call in self.mission.capture.call_args_list], [10, 20])
        self.assertEqual([call.args[0] for call in self.mission.event.call_args_list], ['PHOTO', 'PHOTO'])

    def test_multiple_crossings_do_not_reuse_one_image(self):
        self.segment.advance(self.position(1, 31))
        self.segment.close()
        self.assertEqual([call.args[0]['distance_m'] for call in self.mission.capture.call_args_list], [30])
        self.assertEqual([(call.args[0], call.kwargs['distance_m']) for call in self.mission.event.call_args_list],
                         [('MISSED', 10), ('MISSED', 20), ('PHOTO', 30)])

    def test_unstable_pose_defers_shutter_and_keeps_only_latest_interval(self):
        self.mission.pose.return_value = {'stable': False}
        self.segment.advance(self.position(1, 11))
        self.mission.capture.assert_not_called()
        self.mission.pose.return_value = {'stable': True}
        self.segment.advance(self.position(2, 13))
        self.mission.capture.assert_called_once()
        self.mission.pose.return_value = {'stable': False}
        self.segment.advance(self.position(3, 21))
        self.segment.close()
        self.assertEqual([(call.args[0], call.kwargs['distance_m']) for call in self.mission.event.call_args_list],
                         [('PHOTO', 10), ('MISSED', 20)])


class ReplayFlight:
    def __init__(self, mode):
        self.mode = mode
        self.now = 0
        self.sent = []
        self.acks = {}

    def poll(self, _timeout):
        self.now += .2

    def guided(self):
        pass

    def reposition(self, _point, speed):
        self.sent.append((self.now, speed))
        if self.mode != 'ack_lost':
            self.acks[192] = 0

    def wait(self, predicate, _timeout, _description):
        return predicate()

    def position(self):
        elapsed = self.now - self.sent[-1][0] if self.sent else 0
        if self.mode == 'dropout' and 0 < elapsed < 3:
            return None
        if self.mode == 'ack_lost':
            error = max(0, 3 - elapsed)
        elif self.mode == 'fine':
            error = 1 if len(self.sent) <= 1 else 0
        elif self.mode == 'retry':
            error = 3 if len(self.sent) <= 1 else 0
        elif self.mode == 'timeout':
            error = 3
        else:
            error = 0
        return dict(sample=round(self.now * 1000), lat=22 + error / 111195, lon=108,
                    height_m=8, horizontal_speed=1 if self.mode == 'ack_lost' and error else 0,
                    vertical_speed=0)


class MissionTargetTest(unittest.TestCase):
    def run_target(self, scenario, arrival=None):
        flight = ReplayFlight(scenario)
        mission = Mission.__new__(Mission)
        mission.flight = flight
        mission.arrival = arrival or load_config(DEFAULT_CONFIG)[1]
        mission.sample = flight.position
        events = []
        mission.event = lambda kind, **payload: events.append((kind, payload))
        point = dict(id='B', lat=22, lon=108, height_m=8, height_ref='HOME_RELATIVE', speed_mps=2)
        with patch('mission.time.monotonic', side_effect=lambda: flight.now):
            result = mission.target(point, None)
        return flight, result, events

    def test_missing_ack_with_progress_does_not_resend(self):
        flight, result, events = self.run_target('ack_lost')
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(events[-1][0], 'ARRIVED')
        self.assertGreaterEqual(flight.now, 4)

    def test_inner_outer_band_uses_low_speed(self):
        flight, result, _ = self.run_target('fine')
        self.assertEqual(result['fine_adjustments'], 1)
        self.assertEqual([speed for _, speed in flight.sent], [2, .5])

    def test_outside_band_resends_at_cruise_speed(self):
        flight, result, _ = self.run_target('retry')
        self.assertEqual(result['fine_adjustments'], 0)
        self.assertEqual([speed for _, speed in flight.sent], [2, 2])

    def test_position_gap_restarts_stability_window(self):
        flight, result, _ = self.run_target('dropout')
        self.assertEqual(result['attempts'], 1)
        self.assertGreaterEqual(flight.now, flight.sent[0][0] + 4)

    def test_attempts_are_bounded(self):
        with self.assertRaisesRegex(RuntimeError, '指点次数耗尽'):
            self.run_target('timeout')

    def test_custom_tolerance_and_stability_change_arrival(self):
        with TemporaryDirectory() as directory:
            custom = Path(directory) / 'config.json'
            config = effective_config(json.loads(DEFAULT_CONFIG.read_text(encoding='utf-8')))
            config['arrival'].update(horizontal_tolerance_m=1.2, stable_s=2.5)
            custom.write_text(json.dumps(config), encoding='utf-8')
            _, arrival = load_config(custom)
        flight, result, events = self.run_target('fine', arrival)
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(events[-1][0], 'ARRIVED')
        self.assertGreaterEqual(flight.now - flight.sent[0][0], 2.5)

    def test_legacy_custom_config_uses_default_arrival(self):
        with TemporaryDirectory() as directory:
            custom = Path(directory) / 'config.json'
            custom.write_text('{"max_waypoints": 80}', encoding='utf-8')
            max_waypoints, arrival = load_config(custom)
        self.assertEqual(max_waypoints, 80)
        self.assertEqual(arrival, load_config(DEFAULT_CONFIG)[1])


if __name__ == '__main__':
    unittest.main()
