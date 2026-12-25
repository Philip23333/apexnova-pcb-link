"""NJ535S mission execution over the J14 service. Telemetry-based command recovery."""
import math
import time
from contextlib import contextmanager
from .config_model import ACK_RECOVERY_DEFAULTS
from .vkfly_state import VKFlyState


class _RetryStateChanged(RuntimeError):
    def __init__(self, state):
        super().__init__(state or 'unknown')
        self.state = state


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

    def __init__(self, telemetry, timing, recovery=None, event=None):
        super().__init__(telemetry, timing)
        self.first_point = False
        self.acks = {}
        self.command_uncertain = False
        self.next_send = 0
        self.recovery = ACK_RECOVERY_DEFAULTS if recovery is None else recovery
        self.event = event or (lambda *args, **kwargs: None)
        self.point_recovered = False
        self.recovery_telemetry = False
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
        self.sent_ns = time.monotonic_ns()
        try:
            reply = self.telemetry.mission_command(request)
        except (ConnectionError, ValueError) as error:
            reply = {'error': str(error)}
        finally:
            self.next_send = time.monotonic() + 2.05
        from .j14_commands import matches_reply
        matched = matches_reply(reply, request)
        accepted = matched and reply['result'] == 0 and reply.get('ok') is True and reply.get('wire_request_confirmed') is True
        if accepted:
            outcome = 'accepted'
        elif matched and reply['result'] != 0:
            outcome = 'rejected'
        elif reply.get('delivery'):
            outcome = reply['delivery']
        else:
            outcome = 'ack_missing' if reply.get('tx_check') else 'delivery_unknown'
        self.event('FLIGHT_COMMAND_RESULT', operation=operation, request_started_ns=self.sent_ns,
                   outcome=outcome, result=reply.get('result'), result_param2=reply.get('result_param2'),
                   reason=reply.get('error'), **fields)
        self.command_uncertain = not accepted or operation in ('land', 'rtl')
        self.poll(0)
        if outcome == 'rejected':
            raise RuntimeError(f"VKFly {operation} 未确认，飞控拒绝，结果 {reply['result']}，原因 {reply.get('result_param2')}")
        self.in_progress = outcome == 'in_progress'
        return accepted

    @contextmanager
    def _recovery_telemetry_limits(self):
        self.recovery_telemetry = True
        try:
            yield
        finally:
            self.recovery_telemetry = False

    def message(self, name, limit=2, *, gps_id=None):
        if self.recovery_telemetry:
            if name == 'SYS_STATUS':
                return super().message(name, limit, recovery=True)
            if name == 'GLOBAL_POSITION_INT':
                return super().message(name, self.recovery['position_max_age_s'], recovery=True)
            if name in ('HEARTBEAT', 'GPS_INPUT', 'POSITION_TARGET_GLOBAL_INT'):
                return super().message(name, self.recovery['other_max_age_s'], recovery=True, gps_id=gps_id)
        return super().message(name, limit, gps_id=gps_id)

    def _after(self, name, max_age=2):
        msg = self.message(name, max_age)
        return msg if msg and msg['rx_monotonic_ns'] > self.sent_ns else None

    def _observe(self, evidence, seconds, retry_evidence):
        deadline = time.monotonic() + seconds
        previous, count = None, 0
        while True:
            status, stamp = evidence()
            if status == 'applied':
                return status
            if status != retry_evidence:
                previous, count = None, 0
            elif stamp != previous:
                previous, count = stamp, count + 1
            if time.monotonic() >= deadline:
                return retry_evidence if status == retry_evidence and count >= 2 else 'unknown'
            self.poll()

    def _recover(self, operation, guard, evidence, *, retry_evidence='unchanged', **fields):
        limit = self.recovery[operation + '_retries']
        retries_sent = 0
        for attempt in range(limit + 1):
            try:
                if self._request(operation, guard, **fields):
                    return False
                retries_sent = attempt  # 第 0 轮为首次发送，补发前被中止的轮次不计入。
            except _RetryStateChanged as changed:
                status = changed.state or 'unknown'
                self.event('FLIGHT_COMMAND_RECOVERY', operation=operation, attempt=attempt,
                           evidence=status, before_retry=True, retries_sent=retries_sent,
                           retry_limit=limit, **fields)
                if status == 'applied':
                    self.command_uncertain = False
                    return True
                break
            with self._recovery_telemetry_limits():
                status = self._observe(evidence, self.recovery[operation + '_observe_s'], retry_evidence)
            self.event('FLIGHT_COMMAND_RECOVERY', operation=operation, attempt=attempt + 1,
                       evidence=status, retries_sent=retries_sent, retry_limit=limit, **fields)
            if status == 'applied':
                self.command_uncertain = False
                return True
            if status != retry_evidence or attempt >= limit or self.in_progress:
                break
            guard = self._retry_guard(guard, evidence, retry_evidence)
        if limit == 0:
            detail = f'未收到有效 ACK，配置未启用重试，遥测判定 {status}'
        elif retries_sent == limit:
            detail = f'ACK 重试次数耗尽，仍未收到有效 ACK，遥测判定 {status}'
        elif status == 'unknown':
            detail = '未收到有效 ACK，遥测判定 unknown，未确认可补发，停止重试'
        elif self.in_progress:
            detail = '未收到最终 ACK，飞控回执仍为执行中，停止重试'
        else:
            detail = f'未收到有效 ACK，遥测判定 {status}，停止重试'
        raise RuntimeError(f'VKFly {operation} {detail}（已重试 {retries_sent}/{limit} 次）')

    def _retry_guard(self, guard, evidence, retry_evidence):
        def check():
            with self._recovery_telemetry_limits():
                status, _ = evidence()
                if status != retry_evidence:
                    raise _RetryStateChanged(status)
                guard()
        return check

    def _arm_evidence(self):
        hb = self._after('HEARTBEAT')
        if hb and self.armed() is True:
            return 'applied', hb['rx_monotonic_ns']
        if hb and self.armed() is False and self._position_after() and self.on_ground():
            return 'unchanged', hb['rx_monotonic_ns']
        return None, None

    def _position_after(self):
        return self._after('GLOBAL_POSITION_INT', self.timing['position_max_age_s'])

    def _takeoff_evidence(self):
        hb, pos, p = self._after('HEARTBEAT'), self._position_after(), self.position()
        if not hb or not pos or not p or self.armed() is not True:
            return None, None
        if self.mode() in ('TAKEOFF', 'LOITER', 'POSHOLD') and (p['height_m'] > .5 or pos['vz'] <= -50):
            return 'applied', pos['rx_monotonic_ns']
        if self.on_ground() and self.mode() in (self.start_mode, 'TAKEOFF'):
            return 'unchanged', pos['rx_monotonic_ns']
        return None, None

    @staticmethod
    def _target_tuple(msg):
        if (not msg or msg.get('coordinate_frame') not in (3, 6)
                or type(msg.get('type_mask')) is not int or msg['type_mask'] & 7):
            return None
        lat, lon, alt = (msg.get(key) for key in ('lat_int', 'lon_int', 'alt'))
        if type(lat) is not int or type(lon) is not int or type(alt) not in (int, float) or not math.isfinite(alt):
            return None
        return lat, lon, alt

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
        self._recover('arm', self.check_ground, self._arm_evidence)
        self.wait(self.armed, self.timing['arm_wait_s'], '确认解锁')
        self._recover('takeoff', self._armed_ground, self._takeoff_evidence, height=height)
        def airborne():
            if self.armed() is not True or self.mode() not in ('TAKEOFF', 'LOITER', 'POSHOLD'):
                raise RuntimeError('起飞状态异常')
            self.check_navigation()
            p = self.position()
            return (self.mode() == 'LOITER' and abs(p['height_m'] - height) <= .5
                    and p['vertical_speed'] <= .2)
        self.wait(airborne, max(self.timing['takeoff_min_wait_s'], height * self.timing['takeoff_seconds_per_m']), '起飞到高')
        self.first_point = True

    heading_in_reposition = True

    def reposition(self, point, speed):
        self.poll(0)
        start = self.position()
        wanted = round(point['lat'] * 1e7), round(point['lon'] * 1e7), point['height_m']

        def evidence():
            msg = self._after('POSITION_TARGET_GLOBAL_INT')
            target = self._target_tuple(msg)
            heartbeat = self._after('HEARTBEAT')
            if not heartbeat or self.armed() is not True or self.mode() not in ('GUIDE_INIT', 'GUIDE', 'LOITER'):
                return None, None
            if (target and abs(target[0] - wanted[0]) <= 2 and abs(target[1] - wanted[1]) <= 2
                    and abs(target[2] - wanted[2]) <= .2):
                return 'applied', msg['rx_monotonic_ns']

            sample = self._position_after()
            position = self.position()
            if not start or not sample or not position or position['height_m'] <= .5:
                return None, None
            if abs(position['height_m'] - start['height_m']) > self.recovery['point_retry_height_tolerance_m']:
                return None, None
            try:
                self.guided()
            except RuntimeError:
                return None, None
            return 'retry_ready', sample['rx_monotonic_ns']

        fields = dict(lat=point['lat'], lon=point['lon'], height=point['height_m'], speed=speed)
        if 'aircraft_heading_deg' in point:
            fields['heading_deg'] = point['aircraft_heading_deg']
        self.point_recovered = self._recover('point', self.guided, evidence, retry_evidence='retry_ready', **fields)
        confirmed_at_ns = self.sent_ns if self.point_recovered else time.monotonic_ns()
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
        if not self.point_recovered:
            self.acks[192] = 0

    def finish(self, action):
        if action not in ('RTL', 'LAND'):
            raise RuntimeError('不支持的实飞收尾动作')
        accepted = self._request(action.lower(), self.guided)
        if not accepted or self.mode() != action:
            self.wait(lambda: self._after('HEARTBEAT') and self.mode() == action, self.timing['finish_mode_wait_s'], '确认收尾模式')
        return self._wait_landed(action)

    def _wait_landed(self, action):
        def landed():
            if self.armed() is False and self.heartbeat()['system_status'] == 3:
                return self.ground_locked()
            if self.mode() not in (action, 'LAND', 'FSLAND'):
                raise RuntimeError('退出自动收尾模式')
            return False
        self.wait(landed, self.timing['land_wait_s'], '落地后上锁')
        return action + '_LANDED'

    def abort(self):
        for attempt in range(self.recovery['rtl_retries'] + 1):
            if attempt:
                time.sleep(self.recovery['rtl_retry_interval_s'])
            self.poll(0)
            if self.ground_locked():
                return 'GROUND_LOCKED'
            if self.mode() in ('RTL', 'LAND', 'FSLAND'):
                return self._wait_landed(self.mode())
            if self.on_ground() and self.armed() is True and self.mode() not in ('GUIDE', 'GUIDE_INIT'):
                raise RuntimeError('地面未上锁')
            try:
                self._request('rtl', lambda: None)
            except RuntimeError as error:
                self.event('FLIGHT_RTL_ATTEMPT_FAILED', attempt=attempt + 1, reason=str(error))
            deadline = time.monotonic() + self.timing['finish_mode_wait_s']
            while time.monotonic() < deadline:
                if self.ground_locked():
                    return 'GROUND_LOCKED'
                if self.mode() in ('RTL', 'LAND', 'FSLAND'):
                    return self._wait_landed(self.mode())
                self.poll()
        raise RuntimeError('RTL 重试总次数耗尽，返航或落地未确认')
