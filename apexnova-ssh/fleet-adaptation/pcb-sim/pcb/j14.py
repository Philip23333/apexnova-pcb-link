"""Read real NJ535S telemetry through the existing J14 hardware service."""
import json
import math
import socket
import threading
import time
from datetime import datetime, timezone


from .vkfly_state import vkfly_armed


MAX_STATUS_BYTES = 64 * 1024


class J14Telemetry:
    def __init__(self, config):
        self.config = config
        gps_input_ids = config.get('gps_input_ids', [])
        if (not isinstance(gps_input_ids, list)
                or any(type(instance) is not int or not 0 <= instance <= 255 for instance in gps_input_ids)
                or len(gps_input_ids) != len(set(gps_input_ids))):
            raise ValueError('flight.j14.gps_input_ids 须为不重复的 GPS 实例编号列表（0–255）')
        self.gps_input_ids = tuple(gps_input_ids)
        self.command_lock = threading.Lock()

    def command(self, request):
        from .j14_commands import COMMANDS
        if not isinstance(request, dict) or request.get('command') not in COMMANDS:
            raise ValueError('不支持的观测页指令')
        return self._exchange(request)

    def mission_command(self, request):
        from .j14_commands import validate_mission
        validate_mission(request)
        return self._exchange(request)

    def _exchange(self, request):
        from .j14_commands import validate_request
        validate_request(request)
        if not self.config['enabled']:
            raise RuntimeError('J14 飞控通道未启用')
        if not self.command_lock.acquire(blocking=False):
            raise RuntimeError('已有飞控指令执行中')
        try:
            if request['command'] == 'motor-test':
                snapshot = self.snapshot()
                if not snapshot['connected'] or snapshot.get('values', {}).get('armed') is not False:
                    raise RuntimeError('电机自检要求新鲜心跳且飞控未解锁')
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
                    channel.settimeout(5)
                    channel.connect(str(self.config['socket']))
                    channel.sendall(json.dumps(request).encode())
                    data, _, flags, _ = channel.recvmsg(MAX_STATUS_BYTES)
                if flags & socket.MSG_TRUNC:
                    raise ValueError('J14 指令回包超过上限')
                result = json.loads(data)
                if not isinstance(result, dict) or type(result.get('ok')) is not bool:
                    raise ValueError('J14 指令回包无效')
                if request['command'] == 'vkfly-mission' and not result['ok']:
                    progress = result.get('ack')
                    if isinstance(progress, dict) and progress.get('result') == 5:
                        from .j14_commands import matches_reply
                        if matches_reply(dict(progress, result=0), request):
                            result['delivery'] = 'in_progress'
                return dict(result, command_name=request['command'],
                            checked_at=datetime.now(timezone.utc).isoformat())
            except OSError as error:
                raise ConnectionError('J14 指令连接中断，请核查回执后再操作') from error
        finally:
            self.command_lock.release()

    def snapshot(self):
        result = dict(enabled=self.config['enabled'], connected=False, state='disabled',
                      source='NJ535S / J14', socket=str(self.config['socket']),
                      max_age_s=self.config['max_age_s'],
                      checked_at=datetime.now(timezone.utc).isoformat(), messages={},
                      gps_input_ids=self.gps_input_ids, gps_inputs={})
        if not self.config['enabled']:
            return result
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
                channel.settimeout(self.config['request_timeout_s'])
                channel.connect(str(self.config['socket']))
                channel.sendall(b'status')
                data, _, flags, _ = channel.recvmsg(MAX_STATUS_BYTES)
            if flags & socket.MSG_TRUNC:
                raise ValueError('J14 状态报文超过上限')
            status = json.loads(data)
            if (not isinstance(status, dict) or status.get('ok') is not True
                    or status.get('service') != 'j14-gpio'
                    or not isinstance(status.get('latest'), dict)):
                raise ValueError('J14 状态报文无效')
            now = time.monotonic_ns()
            def sample(record):
                if not isinstance(record, dict) or (record.get('sys'), record.get('comp')) != (1, 1):
                    return None
                tick = record.get('rx_monotonic_ns')
                if type(tick) is not int or tick < 0 or tick > now:
                    return None
                age = (now - tick) / 1_000_000_000
                return dict(data=record, age_s=round(age, 3), fresh=age <= self.config['max_age_s'])

            messages = {name: reading for name, record in status['latest'].items()
                        if (reading := sample(record)) is not None}
            gps_inputs = status.get('gps_inputs')
            if isinstance(gps_inputs, dict):
                for record in gps_inputs.values():
                    reading = sample(record)
                    if reading and record.get('msg') == 'GPS_INPUT' and type(record.get('gps_id')) is int:
                        result['gps_inputs'][record['gps_id']] = reading
            heartbeat = messages.get('HEARTBEAT', {})
            connected = status.get('rx_mode') == 'sampling' and heartbeat.get('fresh', False)
            result.update(connected=connected, state='connected' if connected else 'stale',
                          rx_mode=status.get('rx_mode'), heartbeat_age_s=heartbeat.get('age_s'),
                          rx_frames=status.get('rx_frames', {}), crc_rejects=status.get('crc_rejects'),
                          tx_attempts=status.get('tx_attempts'), tx_complete=status.get('tx_complete'),
                          messages=messages)
            result['values'] = telemetry_values(messages)
        except (OSError, ValueError, TypeError) as error:
            result.update(state='unavailable', error=str(error))
        return result


def telemetry_values(messages):
    def fresh(name):
        message = messages.get(name, {})
        return message.get('data', {}) if message.get('fresh') else {}

    def number(value):
        return value if type(value) in (int, float) and math.isfinite(value) else None

    heartbeat = fresh('HEARTBEAT')
    attitude = fresh('ATTITUDE')
    position = fresh('GLOBAL_POSITION_INT')
    system = fresh('SYS_STATUS')
    voltage = number(system.get('voltage_battery_raw'))
    # VKFly SYS_STATUS uses centivolts, as specified by the NJ535S vendor protocol.
    return dict(armed=vkfly_armed(heartbeat),
                custom_mode=heartbeat.get('custom_mode'), autopilot=heartbeat.get('autopilot'),
                system_status=heartbeat.get('system_status'),
                roll_deg=number(attitude.get('roll_deg')), pitch_deg=number(attitude.get('pitch_deg')),
                yaw_deg=number(attitude.get('yaw_deg')),
                relative_alt_m=number(position.get('relative_alt_m')),
                voltage_v=voltage / 100 if voltage is not None and 0 < voltage < 65535 else None,
                battery_pct=number(system.get('battery_pct')))
