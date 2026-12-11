"""Read real NJ535S telemetry through the existing J14 hardware service."""
import json
import math
import socket
import time
from datetime import datetime, timezone


MAX_STATUS_BYTES = 64 * 1024


class J14Telemetry:
    def __init__(self, config):
        self.config = config

    def snapshot(self):
        result = dict(enabled=self.config['enabled'], connected=False, state='disabled',
                      source='NJ535S / J14', socket=str(self.config['socket']),
                      max_age_s=self.config['max_age_s'],
                      checked_at=datetime.now(timezone.utc).isoformat(), messages={})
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
            messages = {}
            for name, record in status['latest'].items():
                if not isinstance(record, dict) or (record.get('sys'), record.get('comp')) != (1, 1):
                    continue
                tick = record.get('rx_monotonic_ns')
                if type(tick) is not int or tick < 0 or tick > now:
                    continue
                age = (now - tick) / 1_000_000_000
                messages[name] = dict(data=record, age_s=round(age, 3),
                                      fresh=age <= self.config['max_age_s'])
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
    base_mode = heartbeat.get('base_mode')
    voltage = number(system.get('voltage_battery_raw'))
    # VKFly SYS_STATUS uses centivolts, as specified by the NJ535S vendor protocol.
    return dict(armed=bool(base_mode & 128) if type(base_mode) is int else None,
                custom_mode=heartbeat.get('custom_mode'), autopilot=heartbeat.get('autopilot'),
                system_status=heartbeat.get('system_status'),
                roll_deg=number(attitude.get('roll_deg')), pitch_deg=number(attitude.get('pitch_deg')),
                yaw_deg=number(attitude.get('yaw_deg')),
                relative_alt_m=number(position.get('relative_alt_m')),
                voltage_v=voltage / 100 if voltage is not None and 0 < voltage < 65535 else None,
                battery_pct=number(system.get('battery_pct')))
