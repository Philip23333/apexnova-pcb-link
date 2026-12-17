"""Offline NJ535S mission path. No hardware or network."""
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
        return dict(connected=True, messages=messages)

    def mission_command(self, request):
        op = request['operation']
        self.sent.append(op)
        with patch.dict('sys.modules', {'j14_telemetry_rx': SimpleNamespace(mav_crc=lambda *_: 123)}):
            frame = command_frame(request, 1)
        assert frame[7] == (75 if op == 'point' else 76)
        if not self.reject:
            if op == 'arm': self.armed, self.mode = True, 10
            if op == 'takeoff': self.height, self.reason, self.mode = 3000, 9, 11
            if op == 'point': self.pending_modes.extend(self.point_modes)
            if op == 'land': self.mode = 19
        return dict(ok=not self.reject, wire_request_confirmed=True, sys=1, comp=1, msg='COMMAND_ACK',
                    command=MISSION_IDS[op], result=2 if self.reject else 0)


class TestVKFly(TestCase):
    def setUp(self):
        self.link = FakeLink()
        self.flight = VKFlyFlight(self.link, defaults()['flight']['timing'])
        self.point = dict(lat=22, lon=108, height_m=3)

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
