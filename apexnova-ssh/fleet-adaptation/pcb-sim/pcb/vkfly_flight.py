"""NJ535S mission execution over the J14 service. No automatic command retries."""
import time
from .vkfly_state import VKFlyState


def check_pack(pack, segments, telemetry, timing, *, singles=None, real_camera=False):
    flight = pack['flight']
    if any(p['height_ref'] != 'HOME_RELATIVE' for p in flight['points']):
        raise ValueError('VKFly 仅支持相对高度')
    for action in segments.values():
        if not real_camera:
            raise ValueError('VKFly 定距拍照需要真实 C12 云台')
        pose = action['pose'] if 'pose' in action else (singles or {}).get(action['pose_from'], {})
        if 'body_yaw_deg' not in pose:
            raise ValueError('VKFly 定距拍照需要机头相对偏航角 body_yaw_deg')
    if 'HOLD' in (flight['finish'], flight.get('failure_finish')):
        raise ValueError('VKFly 收尾仅支持 LAND 或 RTL')
    VKFlyState(telemetry, timing).check_ground()


class VKFlyFlight(VKFlyState):
    # J14 point navigation does not implement SITL CONDITION_YAW.
    segment_body_yaw = True

    def __init__(self, telemetry, timing):
        super().__init__(telemetry, timing)
        self.first_point = False
        self.acks = {}
        self.command_uncertain = False
        self.next_send = 0
        self.check_ground()

    def close(self):
        # The J14 service owns the serial connection.
        pass

    def wait(self, predicate, seconds, description, *, timeout_message=None):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.poll()
            if not self.heartbeat():
                raise RuntimeError('VKFly 心跳失效')
            result = predicate()
            if result:
                return result
        raise RuntimeError(timeout_message() if timeout_message else f'{description}超时')

    def guided(self):
        if self.armed() is not True or self.mode() != ('LOITER' if self.first_point else 'GUIDE'):
            raise RuntimeError('VKFly 已退出指点模式，停止下发')
        if self.first_point and (self.message('VKFMU_STATUS') or {}).get('loiter_reason') != 9:
            raise RuntimeError('悬停原因不是自动起飞完成，停止指点')
        self.check_navigation()

    def _request(self, operation, guard, **fields):
        while time.monotonic() < self.next_send:
            self.poll(.05)
            guard()
        self.poll(0)
        guard()
        request = dict(command='vkfly-mission', operation=operation, **fields)
        self.command_uncertain = True
        reply = self.telemetry.mission_command(request)
        self.next_send = time.monotonic() + 2.05
        from .j14_commands import matches_reply
        if (reply.get('ok') is not True or reply.get('wire_request_confirmed') is not True
                or not matches_reply(reply, request) or reply.get('result') != 0):
            raise RuntimeError(f"VKFly {operation} 未确认，结果 {reply.get('result')}，原因 {reply.get('result_param2')}")
        self.command_uncertain = operation in ('land', 'rtl')
        self.poll(0)

    def _armed_ground(self):
        if self.armed() is not True or self.mode() not in (self.start_mode, 'TAKEOFF'):
            raise RuntimeError('解锁后模式或状态变化')
        self.check_navigation()
        # NJ535S can enter TAKEOFF at arm, before the height request.
        p = self.position()
        if (not p or abs(p['height_m']) > .5 or p['vertical_speed'] >= .5
                or p['horizontal_speed'] >= .5):
            raise RuntimeError('解锁后无法确认地面静止状态，停止发送起飞指令')

    def takeoff(self, height):
        self.poll(0)
        self.start_mode = self.mode()
        self._request('arm', self.check_ground)
        self.wait(self.armed, self.timing['arm_wait_s'], '确认解锁')
        self._request('takeoff', self._armed_ground, height=height)
        def airborne():
            if self.armed() is not True or self.mode() not in ('TAKEOFF', 'LOITER', 'POSHOLD'):
                raise RuntimeError('起飞状态异常')
            self.check_navigation()
            p = self.position()
            return (self.mode() == 'LOITER' and abs(p['height_m'] - height) <= .5
                    and p['vertical_speed'] <= .2)
        self.wait(airborne, max(self.timing['takeoff_min_wait_s'], height * self.timing['takeoff_seconds_per_m']), '起飞到高')
        self.first_point = True

    def set_photo_heading(self, heading):
        self._request('heading', self.guided, heading_deg=heading)

    def reposition(self, point, speed):
        self._request('point', self.guided, lat=point['lat'], lon=point['lon'],
                      height=point['height_m'], speed=speed)
        confirmed_at_ns = time.monotonic_ns()
        self.first_point = False

        def entered():
            mode = self.mode()
            if self.armed() is not True or mode not in ('GUIDE_INIT', 'GUIDE', 'LOITER'):
                raise RuntimeError('指点期间控制权变化')
            if mode == 'LOITER' and (self.message('VKFMU_STATUS') or {}).get('loiter_reason') != 9:
                raise RuntimeError('指点期间进入悬停')
            # A GUIDE heartbeat cached before command confirmation cannot confirm this point.
            return mode == 'GUIDE' and self.heartbeat()['rx_monotonic_ns'] > confirmed_at_ns

        def timeout_message():
            if self.mode() == 'GUIDE_INIT':
                return 'VKFly 指点初始化超时，最后模式 17'
            return '确认指点模式超时'

        self.wait(entered, self.timing['mode_wait_s'], '确认指点模式', timeout_message=timeout_message)
        self.guided()
        self.acks[192] = 0

    def finish(self, action):
        if action not in ('RTL', 'LAND'):
            raise RuntimeError('不支持的实飞收尾动作')
        self._request(action.lower(), self.guided)
        if self.mode() != action:
            self.wait(lambda: self.mode() == action, self.timing['finish_mode_wait_s'], '确认收尾模式')
        def landed():
            if self.armed() is False and self.heartbeat()['system_status'] == 3:
                p = self.position()
                return p and p['vertical_speed'] <= .2 and p['horizontal_speed'] <= .3
            if self.mode() not in (action, 'LAND'):
                raise RuntimeError('退出自动收尾模式')
            return False
        self.wait(landed, self.timing['land_wait_s'], '落地后上锁')
        return action + '_LANDED'
