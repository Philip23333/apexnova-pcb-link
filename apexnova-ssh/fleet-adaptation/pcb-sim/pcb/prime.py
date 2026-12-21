"""Publish fresh J14 measurements under the aircraft's Prime registration."""
import hmac
import json
import logging
import math
import re
import threading
import time
from contextlib import closing


MODES = {1: 'STANDBY', 3: 'ATTITUDE', 4: 'POSHOLD', 10: 'TAKEOFF', 11: 'LOITER',
         12: 'RTL', 15: 'CRUISE', 18: 'GUIDE', 19: 'LAND', 20: 'FSLAND', 21: 'FOLLOW',
         23: 'WP_ORBIT', 24: 'DYN_TAKEOFF', 25: 'DYN_LAND', 26: 'OBAVOID', 27: 'OFFBOARD',
         28: 'FORMATION'}


def scaled(data, field, scale=1, invalid=None):
    value = data.get(field)
    if type(value) in (int, float) and math.isfinite(value) and value != invalid:
        return value / scale if scale != 1 else value
    return None


def telemetry_frames(snapshot):
    connected = snapshot.get('connected') is True
    messages = snapshot.get('messages', {})
    values = snapshot.get('values', {}) if connected else {}

    def fresh(name):
        entry = messages.get(name, {})
        return entry.get('data', {}) if connected and entry.get('fresh') else {}

    attitude = fresh('ATTITUDE')
    position = fresh('GLOBAL_POSITION_INT')
    gps = fresh('GPS_INPUT') or fresh('GPS_RAW_INT')
    system = fresh('SYS_STATUS')
    hud = fresh('VFR_HUD')
    custom = values.get('custom_mode')
    mode = MODES.get(custom, f'CUSTOM_{custom}') if custom is not None else None
    fix = scaled(gps, 'fix_type')
    satellites = scaled(gps, 'satellites_visible', invalid=255)
    lat = scaled(position, 'lat', 1e7)
    lon = scaled(position, 'lon', 1e7)
    valid = (lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180
             and (lat, lon) != (0, 0) and (fix or 0) >= 2 and (satellites or 0) > 0)
    location = dict(lat_deg=lat if valid else None, lon_deg=lon if valid else None,
                    relative_alt_m=values.get('relative_alt_m'), alt_m=scaled(position, 'alt', 1000),
                    hdg_deg=scaled(position, 'hdg', 100, 65535),
                    vx_m_s=scaled(position, 'vx', 100), vy_m_s=scaled(position, 'vy', 100),
                    vz_m_s=scaled(position, 'vz', 100))
    power = dict(voltage_v=values.get('voltage_v'), current_a=scaled(system, 'current_battery', 100, -1),
                 cpu_load_pct=scaled(system, 'load', 10), throttle_pct=scaled(hud, 'throttle'))
    angles = {field: scaled(attitude, field) for field in ('roll', 'pitch', 'yaw', 'rollspeed', 'pitchspeed', 'yawspeed')}
    battery = values.get('battery_pct')
    age = snapshot.get('heartbeat_age_s')
    health = dict(connected=connected, sampled_at=snapshot.get('checked_at'), heartbeat_age_s=age,
                  armed=values.get('armed'), custom_mode=custom, flight_mode=mode,
                  system_status=values.get('system_status'), attitude=angles, position=location,
                  gps=dict(fix_type=fix, satellites_visible=satellites), power=power,
                  battery_pct=battery if battery is not None and 0 <= battery <= 100 else None,
                  level='OK' if connected and valid else 'WARN',
                  message='飞控心跳正常' if connected else '飞控心跳不可用')
    if connected and not valid:
        health['message'] = '飞控心跳正常，定位无效'
    # J14 reports sample ages in seconds. Preserve missing/stale readings as invalid.
    freshness = {}
    for name in ('GLOBAL_POSITION_INT', 'GPS_INPUT', 'HEARTBEAT', 'SYS_STATUS'):
        entry = messages.get(name, {})
        seconds = scaled(entry, 'age_s')
        age_ms = round(seconds * 1000) if seconds is not None and seconds >= 0 else None
        freshness[name] = dict(age_ms=age_ms, fresh=connected and entry.get('fresh') is True
                               and age_ms is not None and age_ms <= 3000)
    # TianShu reads faults from health. Never turn absent or stale counters into zeros.
    status = freshness['SYS_STATUS']
    health['freshness'] = freshness
    counters = {f'errors_count{i}': system.get(f'errors_count{i}') for i in range(1, 5)}
    if (status['fresh'] and system.get('check_status') == 'VALID'
            and all(type(v) is int and 0 <= v <= 65535 for v in counters.values())):
        warnings = [f'{key}=0x{value:04X}' for key, value in counters.items() if value]
        health['faults'] = dict(counters, messages=warnings)
    else:
        warnings = ['SYS_STATUS 缺失、过期或故障码不完整']
        health['faults'] = dict(messages=warnings)
    if warnings:
        health['level'] = 'WARN'
        health['message'] += '，' + '，'.join(warnings)
    live = dict(type='live', source='pcb-j14', freshness=freshness,
                pose=dict(location, yaw=angles['yaw'], valid=valid, localized=valid,
                          source='gps' if valid else None),
                nav=dict(state=mode.lower() if mode else 'lost', message=mode or ''),
                hud=dict(airspeed_m_s=scaled(hud, 'airspeed'), groundspeed_m_s=scaled(hud, 'groundspeed'),
                         heading_deg=scaled(hud, 'heading'), alt_m=scaled(hud, 'alt'),
                         climb_m_s=scaled(hud, 'climb')))
    return health, live


def receive_nonce(socket, action):
    reply = json.loads(socket.recv())
    if reply.get('action') != action or not re.fullmatch('[0-9a-f]{48}', reply.get('nonce', '')):
        raise ValueError('Invalid Prime acknowledgement')
    return reply['nonce']


def publish(socket, device_id, key, telemetry, dashboard=None):
    nonce = receive_nonce(socket, 'pcb_challenge')
    action = 'pcb_register'
    while True:
        snapshot = telemetry.snapshot() if telemetry else {}
        health, live = telemetry_frames(snapshot)
        if dashboard:
            try:
                observation = dashboard.snapshot(snapshot)
                if len(json.dumps(observation).encode()) <= 16000:
                    health['pcb_dashboard'] = observation
            except Exception:
                logging.exception('PCB dashboard snapshot failed')
        packet = dict(action=action, health=health, live=live)
        if action == 'pcb_register':
            packet['device'] = dict(model='NJ535S', capabilities=['telemetry'])
        body = json.dumps(packet, allow_nan=False, separators=(',', ':'))
        mac = hmac.digest(key, f'{nonce}\n{device_id}\n{body}'.encode(), 'sha256').hex()
        socket.send(json.dumps(dict(id=device_id, body=body, mac=mac)))
        nonce = receive_nonce(socket, 'pcb_ack')
        if dashboard:
            dashboard.acknowledged()
        if action == 'pcb_register':
            logging.info('Prime registered %s', device_id)
            action = 'pcb_telemetry'
        time.sleep(4)


def start_telemetry(path, telemetry, dashboard=None):
    from websocket import create_connection, WebSocketException

    config = json.loads(path.read_text(encoding='utf-8'))
    device_id = config['device_id']
    key = bytes.fromhex(config['key'])
    if not re.fullmatch('[A-Za-z0-9_-]{1,64}', device_id) or len(key) != 32:
        raise ValueError('Invalid Prime registration')
    url = config['url']

    def run():
        while True:
            try:
                with closing(create_connection(url, timeout=8, redirect_limit=0)) as socket:
                    publish(socket, device_id, key, telemetry, dashboard)
            except (OSError, ValueError, TypeError, AttributeError, WebSocketException) as error:
                logging.warning('Prime telemetry %s: %s, retrying', device_id, type(error).__name__)
                time.sleep(5)

    threading.Thread(target=run, name='prime-telemetry', daemon=True).start()
