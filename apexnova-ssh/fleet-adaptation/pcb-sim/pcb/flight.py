"""Native ArduCopter SITL connection, separate from the VKFly serial link."""
import logging
import math
import os
import time

os.environ.setdefault('MAVLINK20', '1')
from pymavlink import mavutil
from .config_model import defaults
from .pcb_log import utc_now

COMMAND_SET_MESSAGE_INTERVAL = 511
COMMAND_SET_MODE = 176
COMMAND_ARM = 400
COMMAND_TAKEOFF = 22
COMMAND_CHANGE_SPEED = 178
COMMAND_REPOSITION = 192
COMMAND_RTL = 20
COMMAND_LAND = 21
TARGET_COMPONENT = 1
COORDINATE_SCALE = 10_000_000
MILLIMETRES_PER_METRE = 1000
CENTIMETRES_PER_METRE = 100
FRAME_GLOBAL_RELATIVE_ALT_INT = 6
FRAME_GLOBAL_INT = 5


def log_value(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return [log_value(item) for item in value]
    return value


class Flight:
    def __init__(self, port, system, heartbeat_max_age=8, journal=None, run_id=None, options=None):
        options = options or defaults()['flight']
        self.timing = options['timing']
        self.source_system, self.source_component = options['source_system'], options['source_component']
        self.link = mavutil.mavlink_connection(f"tcp:{options['host']}:{port}",
                                               source_system=self.source_system, source_component=self.source_component)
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
            for message, interval in options['message_intervals_us'].items():
                self.require(COMMAND_SET_MESSAGE_INTERVAL, int(message), interval)
        except Exception:
            self.close()
            raise

    def close(self):
        self.link.close()

    def poll(self, timeout=.1):
        now = time.monotonic()
        if now - self.heartbeat_at >= self.timing['heartbeat_period_s']:
            self.link.mav.heartbeat_send(6, 8, 0, 0, 4)
            self.heartbeat_at = now
        message = self.link.recv_match(blocking=True, timeout=timeout)
        while message is not None:
            if self.log:
                self.log.record(message, 'RX')
            if message.get_srcSystem() == self.system and message.get_srcComponent() == TARGET_COMPONENT:
                name = message.get_type()
                now = time.monotonic()
                if name == 'COMMAND_ACK':
                    if message.target_system in (0, self.source_system) and message.target_component in (0, self.source_component):
                        self.acks[message.command] = message.result
                else:
                    self.samples[name] = (now, message)
                    if name == 'GLOBAL_POSITION_INT':
                        self.position_received_at = time.time()
            message = self.link.recv_match(blocking=False)
        if self.log:
            self.log.heartbeat(self.heartbeat() is not None)

    def message(self, name, max_age=None):
        if max_age is None:
            max_age = self.timing['message_max_age_s']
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
        pos = self.message('GLOBAL_POSITION_INT', self.timing['position_max_age_s'])
        gps = self.message('GPS_RAW_INT', self.timing['gps_max_age_s'])
        if not pos or not gps or gps.fix_type < 3:
            return None
        return {
            'sample': pos.time_boot_ms, 'received_at': self.position_received_at,
            'lat': pos.lat / COORDINATE_SCALE, 'lon': pos.lon / COORDINATE_SCALE,
            'height_m': pos.relative_alt / MILLIMETRES_PER_METRE, 'msl_m': pos.alt / MILLIMETRES_PER_METRE,
            'horizontal_speed': math.hypot(pos.vx, pos.vy) / CENTIMETRES_PER_METRE, 'vertical_speed': abs(pos.vz) / CENTIMETRES_PER_METRE,
        }

    def attitude(self):
        attitude = self.message('ATTITUDE', self.timing['attitude_max_age_s'])
        return dict(roll=attitude.roll, pitch=attitude.pitch, yaw=attitude.yaw,
                    yaw_rate=attitude.yawspeed, sample=attitude.time_boot_ms) if attitude else None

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
        self.link.mav.command_long_send(self.system, TARGET_COMPONENT, command, 0, *params, *([0] * (7 - len(params))))

    def set_photo_heading(self, heading):
        self.require(115, heading, 0, 0, 0)

    def require(self, command, *params):
        self.send(command, *params)
        self.wait(lambda: command in self.acks, self.timing['ack_wait_s'], f'指令 {command} ACK')
        if self.acks.pop(command) != 0:
            raise RuntimeError(f'飞控拒绝指令 {command}')

    def takeoff(self, height):
        self.wait(self.position, self.timing['position_wait_s'], '定位')
        if self.armed() is not False:
            raise RuntimeError('飞控已解锁或状态未知')
        self.require(COMMAND_SET_MODE, 1, 4)
        self.wait(lambda: self.mode() == 'GUIDED', self.timing['mode_wait_s'], '进入 GUIDED')
        self.require(COMMAND_ARM, 1)
        self.wait(self.armed, self.timing['arm_wait_s'], '解锁')
        self.require(COMMAND_TAKEOFF, 0, 0, 0, 0, 0, 0, height)

        def airborne():
            self.guided()
            pos = self.position()
            return pos and abs(pos['height_m'] - height) <= .5 and pos['vertical_speed'] <= .2

        self.wait(airborne, max(self.timing['takeoff_min_wait_s'], height * self.timing['takeoff_seconds_per_m']), '起飞到高')

    def reposition(self, point, speed):
        self.guided()
        self.require(COMMAND_CHANGE_SPEED, 1, speed, -1)
        self.acks.pop(COMMAND_REPOSITION, None)
        frame = FRAME_GLOBAL_RELATIVE_ALT_INT if point['height_ref'] == 'HOME_RELATIVE' else FRAME_GLOBAL_INT
        self.link.mav.command_int_send(self.system, TARGET_COMPONENT, frame, COMMAND_REPOSITION, 0, 0,
                                       speed, 0, 0, point.get('aircraft_heading_deg', math.nan),
                                       round(point['lat'] * COORDINATE_SCALE), round(point['lon'] * COORDINATE_SCALE), point['height_m'])

    def finish(self, action):
        if action == 'HOLD':
            self.guided()
            return 'GUIDED_HOLD'
        self.guided()
        self.require(COMMAND_RTL if action == 'RTL' else COMMAND_LAND)
        mode = 'RTL' if action == 'RTL' else 'LAND'
        self.wait(lambda: self.mode() == mode or self.armed() is False, self.timing['finish_mode_wait_s'], f'进入 {mode}')

        def landed():
            state = self.message('EXTENDED_SYS_STATE')
            return self.armed() is False and state and state.landed_state == 1

        self.wait(landed, self.timing['land_wait_s'], f'{mode} 落地')
        return f'{mode}_LANDED'


class MavlinkLog:
    def __init__(self, system, journal, run_id=None):
        self.system, self.journal, self.run_id = system, journal, run_id
        self.link_state = None
        self.flight_state = {}
        self.samples = {}
        self.action_id = None

    def evidence(self, names, action_id):
        related = []
        for name in names:
            sample = self.samples.get(name)
            if sample is None:
                continue
            if sample['reference'] is None:
                sample['reference'] = self.journal.record(
                    'sitl', 'ACTION_EVIDENCE', 'RX', sample['data'], execution_id=self.run_id,
                    action_id=action_id, raw=sample['raw'], timestamp=sample['timestamp'])
            if sample['reference'] is not None:
                related.append(sample['reference'])
        return related

    def heartbeat(self, alive):
        if self.link_state == alive:
            return
        if self.link_state is not None or alive:
            kind = 'HEARTBEAT_RESTORED' if alive else 'HEARTBEAT_TIMEOUT'
            self.journal.record('sitl', kind, 'LOCAL', {'available': alive}, execution_id=self.run_id)
        self.link_state = alive

    def record(self, message, direction):
        timestamp = dict(utc_time=utc_now(),
                         monotonic_time=int((time.monotonic() - self.journal.started) * 1000))
        name = message.get_type()
        data = {key: log_value(value) for key, value in message.to_dict().items()}
        sysid, compid = message.get_srcSystem(), message.get_srcComponent()
        msgid = message.get_msgId()
        instance = getattr(message, 'gps_id', None)
        data.update(message_id=msgid, message_type=name, system_id=sysid, component_id=compid, instance=instance,
                    dialect=mavutil.mavlink.__name__,
                    check_status='INVALID' if name == 'BAD_DATA' else
                    'UNKNOWN' if name.startswith('UNKNOWN') else 'VALID')
        raw = message.get_msgbuf()
        if direction == 'RX' and sysid == self.system and compid == TARGET_COMPONENT:
            self.samples[name] = dict(data=data, raw=raw, timestamp=timestamp, reference=None)
        kind = 'DIAGNOSTIC' if name in ('BAD_DATA', 'UNKNOWN') or name.startswith('UNKNOWN_') else 'TELEMETRY'
        group = (direction, sysid, compid, msgid, instance, name, data.get('reason'))
        if (direction == 'TX' and name != 'HEARTBEAT' or name in
                ('COMMAND_LONG', 'COMMAND_INT', 'COMMAND_ACK', 'STATUSTEXT', 'MISSION_ACK',
                 'MISSION_ITEM_REACHED', 'MISSION_REQUEST', 'MISSION_REQUEST_INT')):
            kind, group = name, None
        if direction == 'RX' and sysid == self.system and compid == TARGET_COMPONENT:
            state = None
            if name == 'HEARTBEAT':
                state = (message.custom_mode, bool(message.base_mode & 128))
            elif name == 'GPS_RAW_INT':
                state = message.fix_type
            elif name == 'MISSION_CURRENT':
                state = message.seq
            if state is not None and self.flight_state.get(name) != state:
                self.journal.record('sitl', name + '_CHANGE', direction, dict(data, previous=self.flight_state.get(name)),
                                    execution_id=self.run_id, raw=raw, timestamp=timestamp)
                self.flight_state[name] = state
        if kind == 'DIAGNOSTIC':
            data.pop('data', None)
        self.journal.record('sitl', kind, direction, data, execution_id=self.run_id, raw=raw,
                            action_id=self.action_id if group is None else None,
                            group=group, timestamp=timestamp)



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
