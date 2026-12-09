"""Native ArduCopter SITL connection, separate from the VKFly serial link."""
import logging
import math
import os
import time

os.environ.setdefault('MAVLINK20', '1')
from pymavlink import mavutil


def log_value(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return [log_value(item) for item in value]
    return value


class Flight:
    def __init__(self, port, system, heartbeat_max_age=8, journal=None, run_id=None):
        self.link = mavutil.mavlink_connection(f'tcp:127.0.0.1:{port}',
                                               source_system=252, source_component=191)
        self.system = system
        self.log = MavlinkLog(system, journal, run_id) if journal else None
        if self.log:
            self.link.mav.set_send_callback(self.log.record, 'TX')
        self.heartbeat_max_age = heartbeat_max_age
        self.samples = {}
        self.acks = {}
        self.heartbeat_at = 0
        try:
            heartbeat = self.wait(self.heartbeat, self.heartbeat_max_age, '飞控心跳')
            if heartbeat.autopilot != 3:
                raise RuntimeError('目标飞控类型无效')
            for message, interval in ((33, 200000), (30, 100000), (245, 250000), (24, 500000)):
                self.require(511, message, interval)
        except Exception:
            self.close()
            raise

    def close(self):
        self.link.close()

    def poll(self, timeout=.1):
        now = time.monotonic()
        if now - self.heartbeat_at >= 1:
            self.link.mav.heartbeat_send(6, 8, 0, 0, 4)
            self.heartbeat_at = now
        message = self.link.recv_match(blocking=True, timeout=timeout)
        while message is not None:
            if self.log:
                self.log.record(message, 'RX')
            if message.get_srcSystem() == self.system and message.get_srcComponent() == 1:
                name = message.get_type()
                now = time.monotonic()
                if name == 'COMMAND_ACK':
                    if message.target_system in (0, 252) and message.target_component in (0, 191):
                        self.acks[message.command] = message.result
                else:
                    self.samples[name] = (now, message)
                    if name == 'GLOBAL_POSITION_INT':
                        self.position_received_at = time.time()
            message = self.link.recv_match(blocking=False)
        if self.log:
            self.log.heartbeat(self.heartbeat() is not None)

    def message(self, name, max_age=3):
        sample = self.samples.get(name)
        if sample and time.monotonic() - sample[0] <= max_age:
            return sample[1]
        return None

    def wait(self, predicate, seconds, description):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.poll()
            result = predicate()
            if result:
                return result
        raise RuntimeError(f'{description}超时')

    def position(self):
        pos = self.message('GLOBAL_POSITION_INT', .6)
        gps = self.message('GPS_RAW_INT', 2)
        if not pos or not gps or gps.fix_type < 3:
            return None
        return {
            'sample': pos.time_boot_ms, 'received_at': self.position_received_at,
            'lat': pos.lat / 1e7, 'lon': pos.lon / 1e7,
            'height_m': pos.relative_alt / 1000, 'msl_m': pos.alt / 1000,
            'horizontal_speed': math.hypot(pos.vx, pos.vy) / 100, 'vertical_speed': abs(pos.vz) / 100,
        }

    def attitude(self):
        attitude = self.message('ATTITUDE', .35)
        return dict(roll=attitude.roll, pitch=attitude.pitch, yaw=attitude.yaw) if attitude else None

    def heartbeat(self):
        return self.message('HEARTBEAT', self.heartbeat_max_age)

    def mode(self):
        state = self.heartbeat()
        return mavutil.mode_string_v10(state) if state else None

    def armed(self):
        state = self.heartbeat()
        return bool(state.base_mode & 128) if state else None

    def guided(self):
        if self.mode() != 'GUIDED' or self.armed() is not True:
            raise RuntimeError('飞控保护、失联或控制权丢失')

    def send(self, command, *params):
        self.acks.pop(command, None)
        self.link.mav.command_long_send(self.system, 1, command, 0, *params, *([0] * (7 - len(params))))

    def require(self, command, *params):
        self.send(command, *params)
        self.wait(lambda: command in self.acks, 1, f'指令 {command} ACK')
        if self.acks.pop(command) != 0:
            raise RuntimeError(f'飞控拒绝指令 {command}')

    def takeoff(self, height):
        self.wait(self.position, 6, '定位')
        if self.armed() is not False:
            raise RuntimeError('飞控已解锁或状态未知')
        self.require(176, 1, 4)
        self.wait(lambda: self.mode() == 'GUIDED', 4, '进入 GUIDED')
        self.require(400, 1)
        self.wait(self.armed, 4, '解锁')
        self.require(22, 0, 0, 0, 0, 0, 0, height)

        def airborne():
            self.guided()
            pos = self.position()
            return pos and abs(pos['height_m'] - height) <= .5 and pos['vertical_speed'] <= .2

        self.wait(airborne, max(25, height * 2), '起飞到高')

    def reposition(self, point, speed):
        self.guided()
        self.require(178, 1, speed, -1)
        self.acks.pop(192, None)
        frame = 6 if point['height_ref'] == 'HOME_RELATIVE' else 5
        self.link.mav.command_int_send(self.system, 1, frame, 192, 0, 0,
                                       speed, 0, 0, math.nan,
                                       round(point['lat'] * 1e7), round(point['lon'] * 1e7), point['height_m'])

    def finish(self, action):
        if action == 'HOLD':
            self.guided()
            return 'GUIDED_HOLD'
        self.guided()
        self.require(20 if action == 'RTL' else 21)
        mode = 'RTL' if action == 'RTL' else 'LAND'
        self.wait(lambda: self.mode() == mode or self.armed() is False, 6, f'进入 {mode}')

        def landed():
            state = self.message('EXTENDED_SYS_STATE')
            return self.armed() is False and state and state.landed_state == 1

        self.wait(landed, 180, f'{mode} 落地')
        return f'{mode}_LANDED'


class MavlinkLog:
    def __init__(self, system, journal, run_id=None):
        self.system, self.journal, self.run_id = system, journal, run_id
        self.link_state = None
        self.flight_state = {}

    def heartbeat(self, alive):
        if self.link_state == alive:
            return
        if self.link_state is not None or alive:
            kind = 'HEARTBEAT_RESTORED' if alive else 'HEARTBEAT_TIMEOUT'
            self.journal.record('sitl', kind, 'LOCAL', {'available': alive}, execution_id=self.run_id)
        self.link_state = alive

    def record(self, message, direction):
        name = message.get_type()
        data = {key: log_value(value) for key, value in message.to_dict().items()}
        sysid, compid = message.get_srcSystem(), message.get_srcComponent()
        msgid = message.get_msgId()
        instance = getattr(message, 'gps_id', None)
        data.update(message_id=msgid, system_id=sysid, component_id=compid, instance=instance)
        raw = message.get_msgbuf()
        kind = 'DIAGNOSTIC' if name in ('BAD_DATA', 'UNKNOWN') or name.startswith('UNKNOWN_') else 'TELEMETRY'
        group = (direction, sysid, compid, msgid, instance, name)
        if name in ('COMMAND_LONG', 'COMMAND_INT', 'COMMAND_ACK', 'STATUSTEXT'):
            kind, group = name, None
        if direction == 'RX' and sysid == self.system and compid == 1:
            state = None
            if name == 'HEARTBEAT':
                state = (message.custom_mode, bool(message.base_mode & 128))
            elif name == 'GPS_RAW_INT':
                state = message.fix_type
            if state is not None and self.flight_state.get(name) != state:
                self.journal.record('sitl', name + '_CHANGE', direction, dict(data, previous=self.flight_state.get(name)),
                                    execution_id=self.run_id, raw=raw)
                self.flight_state[name] = state
        if kind == 'DIAGNOSTIC':
            data.pop('data', None)
        self.journal.record('sitl', kind, direction, data, execution_id=self.run_id, raw=raw, group=group)



def observe_sitl(port, system, max_age, journal, idle):
    """Read mirrored SITL datagrams without issuing commands or heartbeats."""
    link = mavutil.mavlink_connection(f'udpin:127.0.0.1:{port}', robust_parsing=True)
    log = MavlinkLog(system, journal)
    last_heartbeat = 0.0
    try:
        while not journal.stopping:
            message = link.recv_match(blocking=True, timeout=.3)
            if not idle():
                last_heartbeat = 0.0
                log.link_state = None
                continue
            if message is not None:
                log.record(message, 'RX')
                if (message.get_type() == 'HEARTBEAT' and message.get_srcSystem() == system
                        and message.get_srcComponent() == 1):
                    last_heartbeat = time.monotonic()
            log.heartbeat(time.monotonic() - last_heartbeat <= max_age)
    except OSError:
        logging.getLogger(__name__).exception('被动 SITL 日志连接已断开')
    finally:
        link.close()
