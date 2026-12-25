"""Offline NJ535S mission path. No hardware or network."""
import struct
import time
from collections import deque
from unittest import TestCase
from unittest.mock import Mock, patch
from types import SimpleNamespace
from pcb.config_model import defaults
from pcb.j14 import J14Telemetry
from pcb.j14_commands import MISSION_IDS, command_frame
from pcb.vkfly_flight import VKFlyFlight, check_pack
from pcb.mission import Segment


class FakeLink:
    mode, armed, height, reason, reject = 11, False, 0, 6, False

    def __init__(self):
        self.sent = []
        self.drop_ack = set()
        self.drop_first = set()
        self.point_modes = (18,)
        self.pending_modes = deque()

    def snapshot(self):
        if self.pending_modes:
            self.mode = self.pending_modes.popleft()
        def msg(**data):
            return dict(fresh=True, data=dict(sys=1, comp=1, check_status='VALID', rx_monotonic_ns=time.monotonic_ns(), **data))
        messages = dict(HEARTBEAT=msg(autopilot=30, type=2, custom_mode=self.mode,
                                      base_mode=1, system_status=4 if self.armed else 3),
                        GPS_INPUT=msg(fix_type=3), SYS_STATUS=msg(errors_count1=0, errors_count2=0),
                        ATTITUDE=msg(roll=0, pitch=0, yaw=0), VKFMU_STATUS=msg(loiter_reason=self.reason),
                        GLOBAL_POSITION_INT=msg(lat=220000000, lon=1080000000, alt=80000, relative_alt=self.height,
                                                vx=0, vy=0, vz=0, time_boot_ms=time.monotonic_ns() // 1000000))
        if self.mode == 19:
            self.mode, self.armed, self.height = 11, False, 0
        return dict(connected=True, rx_mode='sampling', messages=messages)

    def mission_command(self, request):
        op = request['operation']
        self.sent.append(op)
        with patch.dict('sys.modules', {'j14_telemetry_rx': SimpleNamespace(mav_crc=lambda *_: 123)}):
            frame = command_frame(request, 1)
        assert frame[7] == (75 if op == 'point' else 76)
        if op in self.drop_first:
            self.drop_first.remove(op)
            return dict(ok=False, tx_check={'complete': True})
        if not self.reject:
            if op == 'arm': self.armed, self.mode = True, 10
            if op == 'takeoff': self.height, self.reason, self.mode = 3000, 9, 11
            if op == 'point': self.pending_modes.extend(self.point_modes)
            if op in ('land', 'rtl'): self.mode = 19
        if op in self.drop_ack:
            return dict(ok=False, tx_check={'complete': True})
        return dict(ok=not self.reject, wire_request_confirmed=True, sys=1, comp=1, msg='COMMAND_ACK',
                    command=MISSION_IDS[op], result=2 if self.reject else 0)


class TestVKFly(TestCase):
    def setUp(self):
        self.link = FakeLink()
        self.flight = VKFlyFlight(self.link, defaults()['flight']['timing'])
        self.point = dict(lat=22, lon=108, height_m=3)

    def test_point_encodes_configured_heading_in_command_int(self):
        self.link.mode, self.link.armed = 18, True
        with patch.object(self.link, 'mission_command', wraps=self.link.mission_command) as send:
            self.flight.reposition(dict(self.point, aircraft_heading_deg=326), 2)
        request = send.call_args.args[0]
        with patch.dict('sys.modules', {'j14_telemetry_rx': SimpleNamespace(mav_crc=lambda *_: 123)}):
            frame = command_frame(request, 1)
            self.assertEqual(frame[7], 75)
            self.assertEqual(struct.unpack_from('<f', frame, 22)[0], 326)
            del request['heading_deg']
            self.assertEqual(struct.unpack_from('<f', command_frame(request, 1), 22)[0], 0)

    def test_sys_status_age_and_fault_checks(self):
        status = self.flight.snapshot['messages']['SYS_STATUS']['data']
        now = time.monotonic_ns()
        with patch('pcb.vkfly_state.time.monotonic_ns', return_value=now):
            status['rx_monotonic_ns'] = now - 2_017_000_000
            self.flight.check_navigation()
            for code in ('errors_count1', 'errors_count2'):
                status[code] = 1
                with self.assertRaisesRegex(RuntimeError, '系统状态'):
                    self.flight.check_navigation()
                status[code] = 0
            status['rx_monotonic_ns'] = now - 3_001_000_000
            with self.assertRaisesRegex(RuntimeError, '系统状态'):
                self.flight.check_navigation()
            self.flight.timing['sys_status_max_age_s'] = 2
            status['rx_monotonic_ns'] = now - 2_017_000_000
            with self.assertRaisesRegex(RuntimeError, '系统状态'):
                self.flight.check_navigation()

    def test_gps_input_prefers_primary_and_checks_backup_independently(self):
        snapshot = self.flight.snapshot
        now = time.monotonic_ns()
        gps = snapshot['messages']['GPS_INPUT']
        gps['data'].update(gps_id=0, fix_type=0)
        snapshot.update(gps_input_ids=(1, 2), gps_inputs={
            gps_id: dict(gps, data=dict(gps['data'], gps_id=gps_id, fix_type=3,
                                       rx_monotonic_ns=now + (gps_id - 2) * 10_000_000))
            for gps_id in (1, 2)
        })
        primary = snapshot['gps_inputs'][1]['data']
        backup = snapshot['gps_inputs'][2]['data']
        with patch('pcb.vkfly_state.time.monotonic_ns', return_value=now):
            self.flight.check_navigation()
            self.assertEqual(self.flight.gps_input()['gps_id'], 1)
            primary['fix_type'] = 0
            self.flight.check_navigation()
            self.assertEqual(self.flight.gps_input()['gps_id'], 2)
            primary['fix_type'] = 3
            primary['rx_monotonic_ns'] = now - 2_001_000_000
            with self.flight._recovery_telemetry_limits():
                self.assertEqual(self.flight.gps_input()['gps_id'], 1)
            backup['check_status'] = 'INVALID'
            with self.assertRaisesRegex(RuntimeError, 'GPS_INPUT 实例 1, 2'):
                self.flight.check_navigation()

    def test_recovery_telemetry_uses_configured_age_and_send_time(self):
        now = time.monotonic_ns()
        self.flight.sent_ns = now - 4_000_000_000
        self.flight.snapshot.update(connected=False)
        messages = self.flight.snapshot['messages']
        with patch('pcb.vkfly_state.time.monotonic_ns', return_value=now):
            for name, age in (('HEARTBEAT', 3500), ('GPS_INPUT', 3500), ('GLOBAL_POSITION_INT', 1500)):
                messages[name]['data']['rx_monotonic_ns'] = now - age * 1_000_000
                messages[name]['fresh'] = False
            self.assertIsNone(self.flight.position())
            with self.flight._recovery_telemetry_limits():
                self.assertEqual(self.flight._arm_evidence()[0], 'unchanged')
                messages['GLOBAL_POSITION_INT']['data']['rx_monotonic_ns'] = now - 2_001_000_000
                self.assertIsNone(self.flight._position_after())
                self.flight.sent_ns = now - 3_000_000_000
                self.assertIsNone(self.flight._after('HEARTBEAT'))
            self.assertIsNone(self.flight.heartbeat())

    def recovery_timing(self):
        self.flight.recovery = dict(self.flight.recovery, arm_observe_s=.25, takeoff_observe_s=.25,
                                    finish_mode_wait_s=.25, rtl_retry_interval_s=.01)
        self.flight.timing = dict(self.flight.timing, finish_mode_wait_s=.25)

    def test_missing_arm_and_takeoff_ack_uses_telemetry(self):
        self.link.drop_ack = {'arm', 'takeoff'}
        self.recovery_timing()
        self.flight.takeoff(3)
        self.assertEqual(self.link.sent, ['arm', 'takeoff'])

    def test_unchanged_armed_ground_state_allows_one_takeoff_retry(self):
        self.link.drop_first = {'takeoff'}
        self.recovery_timing()
        self.flight.takeoff(3)
        self.assertEqual(self.link.sent, ['arm', 'takeoff', 'takeoff'])

    def test_unchanged_locked_ground_state_allows_one_arm_retry(self):
        self.link.drop_first = {'arm'}
        self.recovery_timing()
        self.flight.takeoff(3)
        self.assertEqual(self.link.sent, ['arm', 'arm', 'takeoff'])

    def test_missing_arm_ack_and_telemetry_never_retries(self):
        self.recovery_timing()
        self.flight.recovery['arm_retries'] = 10
        send = self.link.mission_command
        def lose_link(request):
            result = send(request)
            self.link.snapshot = lambda: {'connected': False, 'messages': {}}
            return result
        self.link.drop_ack = {'arm'}
        self.link.mission_command = lose_link
        with self.assertRaisesRegex(RuntimeError, '遥测判定 unknown.*已重试 0/10 次'):
            self.flight.takeoff(3)
        self.assertEqual(self.link.sent, ['arm'])

    def test_missing_takeoff_ack_reports_retry_exhaustion(self):
        self.flight.recovery['takeoff_retries'] = 2

        def missing_ack(request):
            self.link.sent.append(request['operation'])
            return dict(ok=False, tx_check={'complete': True})

        with patch.object(self.link, 'mission_command', side_effect=missing_ack), \
             patch.object(self.flight, '_observe', return_value='unchanged'), \
             patch.object(self.flight, '_retry_guard', side_effect=lambda guard, *_: guard), \
             patch('pcb.vkfly_flight.time.monotonic', side_effect=iter(range(0, 100, 3))):
            with self.assertRaisesRegex(RuntimeError, 'ACK 重试次数耗尽，仍未收到有效 ACK.*已重试 2/2 次'):
                self.flight._recover('takeoff', lambda: None, self.flight._takeoff_evidence, height=20)
        self.assertEqual(self.link.sent, ['takeoff', 'takeoff', 'takeoff'])

    def test_unknown_before_takeoff_retry_does_not_count_unsent_retry(self):
        self.flight.recovery['takeoff_retries'] = 10
        self.link.drop_first = {'takeoff'}
        with patch.object(self.flight, '_observe', return_value='unchanged'):
            with self.assertRaisesRegex(RuntimeError, '遥测判定 unknown.*已重试 0/10 次'):
                self.flight._recover('takeoff', lambda: None, lambda: (None, None), height=20)
        self.assertEqual(self.link.sent, ['takeoff'])

    def test_missing_point_ack_retries_at_stable_height_without_target_feedback(self):
        self.flight.first_point = True
        self.link.mode, self.link.armed, self.link.height, self.link.reason = 11, True, 3000, 9
        self.flight.recovery = dict(self.flight.recovery, point_observe_s=.25)
        self.link.drop_first = {'point'}
        self.flight.reposition(dict(self.point, lat=22.0001, height_m=4), 1)
        self.assertEqual(self.link.sent, ['point', 'point'])

    def test_missing_point_ack_will_not_retry_after_leaving_height_or_pointing_mode(self):
        self.flight.recovery = dict(self.flight.recovery, point_observe_s=.25)
        original_send = self.link.mission_command
        for mode, height in ((18, 2000), (4, 3000), (18, 0)):
            with self.subTest(mode=mode, height=height):
                self.flight.next_send = 0
                self.link.sent.clear()
                self.link.mode, self.link.armed, self.link.height = 18, True, 3000
                self.link.drop_first = {'point'}

                def drop_and_change(request):
                    result = original_send(request)
                    self.link.mode, self.link.height = mode, height
                    return result

                self.link.mission_command = drop_and_change
                with self.assertRaisesRegex(RuntimeError, '遥测判定 unknown'):
                    self.flight.reposition(self.point, 1)
                self.assertEqual(self.link.sent, ['point'])

    def test_rtl_retries_without_guided_mode_and_observes_landing(self):
        self.link.mode, self.link.armed, self.link.height = 4, True, 3000
        self.link.drop_first = {'rtl'}
        self.link.drop_ack = {'rtl'}
        self.recovery_timing()
        self.assertEqual(self.flight.abort(), 'LAND_LANDED')
        self.assertEqual(self.link.sent, ['rtl', 'rtl'])

    def test_distance_preflight(self):
        flight = dict(points=[dict(height_ref='HOME_RELATIVE')], finish='RTL')
        pose = dict(body_yaw_deg=0, pitch_deg=90, yaw_deg=240)
        def check(action, real=True):
            check_pack(dict(flight=flight), {('P1', 'P2'): action}, self.link, self.flight.timing,
                       singles={'P1': pose}, real_camera=real)
        check(dict(pose=pose))
        check(dict(pose_from='P1'))
        with self.assertRaisesRegex(ValueError, 'body_yaw_deg'):
            check(dict(pose=dict(yaw_deg=240, pitch_deg=90)))
        with self.assertRaisesRegex(ValueError, 'C12'):
            check(dict(pose=pose), False)
        flight['points'][0]['height_ref'] = 'MSL'
        with self.assertRaisesRegex(ValueError, '相对高度'):
            check(dict(pose=pose))
        self.assertEqual(self.link.sent, [])

    def test_distance_shutter_checks_feedback_and_control(self):
        self.link.mode, self.link.armed = 18, True
        mission = Mock(flight=self.flight, camera=SimpleNamespace(uses_body_yaw=True))
        mission.pose.return_value = dict(stable=True, feedback=True)
        segment = Segment(mission, dict(id='P1', lat=22, lon=108),
                          dict(id='P2', lat=22, lon=108.001), 10, dict(body_yaw_deg=0, pitch_deg=90))
        segment.prepare()
        segment.track(dict(sample=1, lat=22, lon=108))
        mission.pose.return_value = dict(stable=True, feedback=False)
        segment.advance(dict(sample=2, lat=22, lon=108.0001))
        mission.capture.assert_not_called()
        mission.pose.return_value = dict(stable=True, feedback=True)
        self.link.mode = 4
        with self.assertRaisesRegex(RuntimeError, '指点模式'):
            segment.advance(dict(sample=3, lat=22, lon=108.00011))
        mission.capture.assert_not_called()
        self.link.mode = 18
        segment.advance(dict(sample=4, lat=22, lon=108.00012))
        mission.capture.assert_called_once_with(dict(from_point='P1', to_point='P2', distance_m=10),
                                                dict(stable=True, feedback=True))
        self.assertEqual(self.link.sent, [])

    def test_takeoff_point_land(self):
        self.flight.takeoff(3)
        self.flight.reposition(self.point, 1)
        self.assertEqual(self.flight.finish('LAND'), 'LAND_LANDED')
        self.assertEqual(self.link.sent, ['arm', 'takeoff', 'point', 'land'])

    def test_point_waits_for_guide_after_initialization(self):
        self.link.mode, self.link.armed = 18, True
        self.link.point_modes = (17, 17, 18)
        self.flight.reposition(self.point, 1)
        self.assertEqual(self.flight.mode(), 'GUIDE')
        self.assertEqual(self.flight.acks, {192: 0})
        self.assertEqual(self.link.sent, ['point'])

    def test_point_initialization_times_out(self):
        self.link.mode, self.link.armed = 18, True
        self.link.point_modes = (17,)
        self.flight.timing['mode_wait_s'] = 0.2
        with self.assertRaisesRegex(RuntimeError, '指点初始化超时，最后模式 17'):
            self.flight.reposition(self.point, 1)
        self.assertEqual(self.flight.acks, {})
        self.assertEqual(self.link.sent, ['point'])

    def test_point_initialization_stops_on_poshold(self):
        self.link.mode, self.link.armed = 18, True
        self.link.point_modes = (17, 17, 4, 18)
        with self.assertRaisesRegex(RuntimeError, '指点期间控制权变化'):
            self.flight.reposition(self.point, 1)
        self.assertEqual(self.flight.mode(), 'POSHOLD')
        self.assertEqual(self.flight.acks, {})
        self.assertEqual(self.link.sent, ['point'])

    def test_point_initialization_before_request_blocks_send(self):
        self.link.mode, self.link.armed = 17, True
        with self.assertRaisesRegex(RuntimeError, '已退出指点模式'):
            self.flight.reposition(self.point, 1)
        self.assertEqual(self.link.sent, [])

    def test_vendor_status(self):
        from pcb.j14 import telemetry_values
        for status, expected in [(3, False), (4, True), (5, None), (None, None), ('4', None)]:
            heartbeat = self.flight.heartbeat()
            heartbeat.update(base_mode=1, system_status=status)
            self.assertIs(self.flight.armed(), expected)
            self.assertIs(telemetry_values(self.flight.snapshot['messages'])['armed'], expected)
        self.flight.snapshot['messages']['HEARTBEAT']['fresh'] = False
        self.assertIsNone(self.flight.armed())

    def test_no_takeoff_if_already_climbing_or_mode_changed(self):
        for mode, height in [(10, 1500), (18, 0)]:
            self.link.mode, self.link.armed, self.link.height = mode, True, height
            self.flight.start_mode = 11
            self.flight.poll(0)
            with self.assertRaises(RuntimeError):
                self.flight._armed_ground()
        self.assertFalse(self.link.sent)

    def test_takeover(self):
        self.link.mode, self.link.armed = 4, True
        with self.assertRaises(RuntimeError):
            self.flight.reposition(self.point, 1)
        self.assertFalse(self.link.sent)

    def test_rejection(self):
        self.link.reject = True
        with self.assertRaises(RuntimeError):
            self.flight.takeoff(3)
        self.assertEqual(self.link.sent, ['arm'])

    def test_dashboard_cannot_call_mission(self):
        with self.assertRaises(ValueError):
            J14Telemetry({}).command(dict(command='vkfly-mission', operation='arm'))
