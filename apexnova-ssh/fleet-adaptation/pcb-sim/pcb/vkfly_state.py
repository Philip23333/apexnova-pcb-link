"""VKFly NJ535S mission telemetry. Reads J14 snapshots, never opens a SITL link."""
import math
import time

MODES = {1: 'STANDBY', 3: 'ATTITUDE', 4: 'POSHOLD', 10: 'TAKEOFF', 11: 'LOITER',
         12: 'RTL', 17: 'GUIDE_INIT', 18: 'GUIDE', 19: 'LAND', 20: 'FSLAND'}


def vkfly_armed(heartbeat):
    # NJ535S vendor readme §2.1: base_mode only signals custom mode.
    status = (heartbeat or {}).get('system_status')
    if type(status) is int and status in (3, 4):
        return status == 4
    return None


class VKFlyState:
    def __init__(self, telemetry, timing):
        self.telemetry = telemetry
        self.timing = timing
        self.poll(0)

    def poll(self, timeout=.1):
        if timeout:
            time.sleep(timeout)
        self.snapshot = self.telemetry.snapshot()

    def message(self, name, limit=2, *, recovery=False, gps_id=None):
        if recovery:
            if self.snapshot.get('rx_mode') != 'sampling':
                return None
        elif self.snapshot.get('connected') is not True:
            return None
        if gps_id is None:
            msg = self.snapshot['messages'].get(name, {})
        else:
            msg = self.snapshot.get('gps_inputs', {}).get(gps_id, {})
        data = msg.get('data', {})
        tick = data.get('rx_monotonic_ns')
        if ((not recovery and not msg.get('fresh')) or data.get('check_status') != 'VALID'
                or (data.get('sys'), data.get('comp')) != (1, 1)
                or type(tick) is not int or not 0 <= time.monotonic_ns() - tick <= limit * 1e9):
            return None
        return data

    def heartbeat(self):
        hb = self.message('HEARTBEAT')
        if hb and hb.get('autopilot') == 30 and hb.get('type') == 2:
            return hb

    def armed(self):
        return vkfly_armed(self.heartbeat())

    def mode(self):
        return MODES.get((self.heartbeat() or {}).get('custom_mode'))

    def gps_input(self):
        limit = self.timing['gps_max_age_s']
        for gps_id in self.snapshot.get('gps_input_ids') or (None,):
            gps = self.message('GPS_INPUT', limit, gps_id=gps_id)
            if gps and gps.get('fix_type') in (3, 4, 5, 6):
                return gps
        return None

    def position(self):
        p = self.message('GLOBAL_POSITION_INT', self.timing['position_max_age_s'])
        if not p or not self.gps_input():
            return None
        if any(type(p.get(k)) is not int for k in ('lat', 'lon', 'alt', 'relative_alt', 'vx', 'vy', 'vz', 'time_boot_ms')):
            return None
        if abs(p['lat']) > 900000000 or abs(p['lon']) > 1800000000 or not (p['lat'] or p['lon']):
            return None
        return dict(sample=p['time_boot_ms'], received_at=time.time() - (time.monotonic_ns() - p['rx_monotonic_ns']) / 1e9,
                    lat=p['lat'] / 1e7, lon=p['lon'] / 1e7, height_m=p['relative_alt'] / 1000,
                    msl_m=p['alt'] / 1000, horizontal_speed=math.hypot(p['vx'], p['vy']) / 100,
                    vertical_speed=abs(p['vz']) / 100)

    def attitude(self):
        a = self.message('ATTITUDE', self.timing['attitude_max_age_s'])
        axes = ('roll', 'pitch', 'yaw')
        if a and all(type(a.get(k)) in (float, int) and math.isfinite(a[k]) for k in axes):
            return {**{k: a[k] for k in axes}, 'yaw_rate': a.get('yawspeed'),
                    'sample': a['rx_monotonic_ns']}

    def check_navigation(self):
        status = self.message('SYS_STATUS', self.timing['sys_status_max_age_s'])
        if not status or status.get('errors_count1') != 0 or status.get('errors_count2') != 0:
            raise RuntimeError('VKFly 系统状态过期或存在故障码')
        if not self.position():
            if not self.gps_input():
                instances = self.snapshot.get('gps_input_ids')
                labels = ', '.join(map(str, instances)) if instances else '未指定'
                raise RuntimeError(f'VKFly 定位或姿态不可用：GPS_INPUT 实例 {labels} 无新鲜有效的 3D 定位')
            raise RuntimeError('VKFly 定位或姿态不可用：GLOBAL_POSITION_INT 过期或无效')
        if not self.attitude():
            raise RuntimeError('VKFly 定位或姿态不可用：ATTITUDE 过期或无效')

    def check_ground(self):
        if self.armed() is not False or self.heartbeat().get('system_status') != 3:
            raise RuntimeError('未确认 NJ535S 处于未解锁待命状态')
        if self.mode() not in ('STANDBY', 'LOITER', 'POSHOLD'):
            raise RuntimeError('VKFly 当前模式不支持任务准备')
        self.check_navigation()

    def on_ground(self):
        p = self.position()
        return bool(p and abs(p['height_m']) <= .5 and p['vertical_speed'] < .5 and p['horizontal_speed'] < .5)

    def ground_locked(self):
        p = self.position()
        return bool(self.armed() is False and p and abs(p['height_m']) <= .5
                    and p['vertical_speed'] <= .2 and p['horizontal_speed'] <= .3)
