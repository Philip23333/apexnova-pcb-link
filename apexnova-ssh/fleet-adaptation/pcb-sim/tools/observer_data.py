"""Bounded read access and numeric configuration edits for the PCB dashboard."""
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import urllib.request
import urllib.error
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from pcb.config_model import (FIELDS, LOGGING_FILE, MEDIA_FILE, SCHEDULER_FILE, SOURCE_FILE, WAYPOINT_FILE,
                              WAYPOINT_KEYS, at, config_root, effective_config, exclusive_bounds, field_active,
                              load_profile, logging_overrides, split_profile, supported, validate_config,
                              validate_runtime)

RUN_ID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
BASE = Path('/home/neardi/pcb-sim')
REAL_PROFILES = {
    'c12': ('C12 板端', BASE, 'config.json', 'runs-c12', 'current'),
}
SCHEDULER_UNIT = 'apexnova-pcb-scheduler.service'
AGENT_UNIT = 'c12-platform-board-agent.service'

# key, caption, unit, minimum, maximum, integral, default
GROUPS = {'arrival': '到点与重试', 'service': '任务接入', 'flight': '飞控',
          'gimbal': '云台', 'logging': '日志采集', 'mission': '任务调度',
          'photo_retention': '照片保留'}
CONNECTION_FIELDS = (
    ('service.host', 'HTTP 监听地址', '127.0.0.1'),
    ('service.device_id', '设备编号', 'SIM00000000000000001'),
    ('service.data', '运行记录目录', 'runs'),
    ('flight.runtime_file', '机队运行时文件', '../config/fleet/runtime.json'),
    ('flight.j14.socket', '真实飞控 J14 Socket', '/run/j14-gpio/control.sock'),
    ('gimbal.python', '仿真云台解释器', '/usr/bin/python3'),
    ('gimbal.gimbal_prefix', '仿真云台话题前缀', '随设备配置'),
    ('gimbal.camera_topic', '仿真相机话题', '随设备配置'),
    ('gimbal.c12.socket', 'C12 本地套接字', '/run/c12-platform/pcb-task.sock'),
    ('logging.clock_status', '时钟同步状态', 'UNKNOWN'),
    ('logging.spool', '日志目录', 'pcb-logs'),
    ('logging.upload_url', '日志上传', ''),
)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def field_info(doc, version):
    rows = []
    for key, label, unit, low, high, integer, default in FIELDS:
        group = GROUPS.get(key.split('.')[0], '任务接入')
        active = field_active(key, doc, version)
        min_exclusive, max_exclusive = exclusive_bounds(key, integer)
        rows.append(dict(key=key, label=label, unit=unit, group=group, min=low, max=high,
                         integer=integer, min_exclusive=min_exclusive, max_exclusive=max_exclusive,
                         optional=default is None,
                         value=at(doc, key, default) if supported(key, version) else None, enabled=active))
    return rows


def read_view(path, version):
    raw = path.read_bytes()
    doc = json.loads(raw.decode('utf-8-sig'))
    digest = hashlib.sha256(raw)
    options = {}
    split = split_profile(path)
    log_path = path.with_name(LOGGING_FILE if split else 'logging.json')
    if version == 'current' and log_path.is_file():
        log_raw = log_path.read_bytes()
        digest.update(b'\0' + log_raw)
        options = json.loads(log_raw.decode('utf-8-sig'))
    if split:
        for name in (WAYPOINT_FILE, MEDIA_FILE, SOURCE_FILE):
            other = path.with_name(name)
            if other.is_file():
                digest.update(name.encode() + b'\0' + other.read_bytes())
        merged = load_profile(path)
    else:
        merged = logging_overrides(doc, options) if version == 'current' and isinstance(doc, dict) else doc
    effective = effective_config(merged, version)
    fields = field_info(effective, version)
    if split:
        fields = [field for field in fields if not field['key'].startswith(('photo_retention.', 'recording.'))]
    modes = dict(flight=at(effective, 'flight.mode', 'simulation'),
                 gimbal=at(effective, 'gimbal.mode', 'simulation'))
    connection = []
    for key, label, default in CONNECTION_FIELDS:
        if ((version != 'legacy' and not supported(key, version))
                or (version == 'legacy' and key not in {'service.host', 'service.device_id', 'service.data',
                                                        'flight.runtime_file', 'gimbal.python'})
                or (key.startswith('gimbal.c12.') and modes['gimbal'] != 'real')):
            continue
        if version == 'legacy' and key == 'service.host':
            default = '0.0.0.0'
        value = at(effective, key, default)
        if key in ('gimbal.gimbal_prefix', 'gimbal.camera_topic') and not value:
            value = default
        if key == 'logging.upload_url':
            value = '已配置' if value else '未配置'
        connection.append(dict(key=key, label=label, value=value))
    return doc, options, effective, dict(revision=digest.hexdigest(),
                                modes=modes, fields=fields, connection=connection)


def config_view(path, version):
    doc, _, effective, view = read_view(path, version)
    return doc, effective, view


def set_value(doc, key, value, effective):
    if key.endswith(('.0', '.1')):
        base, slot = key.rsplit('.', 1)
        pair = list(at(effective, base, [-90, 90] if 'yaw' in base else [-90, 0]))
        pair[int(slot)] = value
        set_value(doc, base, pair, effective)
        set_value(effective, base, pair, effective)
        return
    parent, *tail = key.split('.')
    if not tail:
        doc[parent] = value
    else:
        set_value(doc.setdefault(parent, {}), '.'.join(tail), value, effective)


@contextmanager
def config_lock(path):
    # flock protects config writes from separate SSH requests on the PCB host.
    if os.name != 'posix':
        yield
        return
    import fcntl
    with path.with_suffix('.dashboard.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save_config(path, version, revision, changes):
    with config_lock(path):
        return write_config(path, version, revision, changes)


def write_config(path, version, revision, changes):
    doc, options, effective, view = read_view(path, version)
    if revision != view['revision']:
        raise RuntimeError('配置已在别处更新，请重新读取后再编辑')
    allowed = {field['key']: field for field in view['fields'] if field['enabled']}
    if not isinstance(changes, dict) or not changes or not changes.keys() <= allowed.keys():
        raise ValueError('包含未启用或未知的配置项')
    split = split_profile(path)
    waypoint_path = path.with_name(WAYPOINT_FILE)
    waypoint = read_json(waypoint_path) if split and waypoint_path.is_file() else {}
    scheduler_changed = waypoint_changed = False
    for key, value in changes.items():
        if key.startswith('logging.'):
            options[key.split('.', 1)[1]] = value
        elif split and key.split('.')[0] in WAYPOINT_KEYS:
            set_value(waypoint, key, value, effective)
            waypoint_changed = True
        else:
            set_value(doc, key, value, effective)
            scheduler_changed = True
        if not key.endswith(('.0', '.1')):
            set_value(effective, key, value, effective)

    validate_config(effective, version)
    if version != 'current' and any(key.startswith('arrival.') for key in changes):
        doc['arrival'] = dict(effective['arrival'])
    values = {field['key']: field['value'] for field in field_info(effective, version)}
    if 'flight.sitl_port' in changes:
        current_port = next(field['value'] for field in view['fields']
                            if field['key'] == 'flight.sitl_port')
        # The scheduler validates the port against the selected vehicle's dedicated port.
        if values['flight.sitl_port'] != current_port:
            runtime = config_root(path) / at(effective, 'flight.runtime_file', '../config/fleet/runtime.json')
            if not runtime.is_file():
                raise ValueError('缺少机队运行时文件，无法校验任务 SITL 端口')
            validate_runtime(effective, read_json(runtime))

    updates = {}
    if any(key.startswith('logging.') for key in changes):
        updates[path.with_name(LOGGING_FILE if split else 'logging.json')] = options
    if scheduler_changed:
        updates[path] = doc
    if waypoint_changed:
        updates[waypoint_path] = waypoint
    save_files(updates)
    return config_view(path, version)[2]


def save_files(updates):
    # Prepare both files before publishing either. Keep the original bytes for rollback.
    originals = {}
    prepared = {}
    published = []
    try:
        for path, doc in updates.items():
            originals[path] = path.read_bytes() if path.exists() else None
            data = json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
            prepared[path] = stage_file(path, data.encode('utf-8'))
        for path, temporary in prepared.items():
            temporary.replace(path)
            published.append(path)
    except OSError:
        for path in published:
            if originals[path] is None:
                path.unlink()
            else:
                prepared[path] = stage_file(path, originals[path])
                prepared[path].replace(path)
        raise
    finally:
        for temporary in prepared.values():
            temporary.unlink(missing_ok=True)


def stage_file(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', suffix='.tmp',
                                     delete=False) as output:
        temporary = Path(output.name)
        try:
            if path.exists():
                os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        except OSError:
            output.close()
            temporary.unlink(missing_ok=True)
            raise
    return temporary


def run_summary(record, run_id):
    events, pack = record['events'], record['pack']
    return dict(id=run_id, device_id=pack['device_id'], finish=pack['flight']['finish'],
                status=record['status'], started_at=events[0]['at'] if events else None,
                updated_at=events[-1]['at'] if events else None)


def list_runs(root):
    runs = []
    for path in root.glob('*/run.json'):
        if not re.fullmatch(RUN_ID, path.parent.name):
            continue
        try:
            runs.append(run_summary(read_json(path), path.parent.name))
        except (FileNotFoundError, KeyError, ValueError):
            continue
    floor = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(runs, key=lambda row: datetime.fromisoformat(row['started_at'])
                  if row['started_at'] else floor, reverse=True)


def tail_lines(path, count, max_bytes):
    if not path.is_file():
        return []
    with path.open('rb') as source:
        size = source.seek(0, os.SEEK_END)
        source.seek(max(0, size - max_bytes))
        if size > max_bytes:
            source.readline()
        return [line.decode('utf-8', 'replace').rstrip() for line in deque(source, maxlen=count)]


def trace_for(directory, run_id, channel='all', before=None):
    rows = deque(maxlen=301)
    seen = False
    for file in ('observer.previous.ndjson', 'observer.ndjson'):
        try:
            with (directory / file).open('rb') as source:
                for line in source:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if record.get('execution_id') != run_id or record.get('source') == 'mission':
                        continue
                    seen = True
                    source_name = record.get('source')
                    uid = (record['utc_time'], record.get('seq', 0))
                    if (channel == 'all' or channel == source_name) and (not before or uid < tuple(before)):
                        rows.append(record)
        except FileNotFoundError:
            continue
    ordered = sorted(rows, key=lambda row: (row['utc_time'], row.get('seq', 0)), reverse=True)
    oldest = ordered[299] if len(ordered) > 300 else None
    return dict(records=ordered[:300], available=seen,
                before=[oldest['utc_time'], oldest.get('seq', 0)] if oldest else None)


def resolve_profile(profile):
    name, base, config, data, version = REAL_PROFILES[profile]
    source = base / 'server.py'
    if source.is_file() and 'from pcb.pcb_log import PcbLog' in source.read_text(encoding='utf-8-sig'):
        version = 'current'
    split = base / 'conf' / SCHEDULER_FILE
    return name, base / data, split if split.is_file() else base / config, version


def profile_status(profile):
    name, root, config, version = resolve_profile(profile)
    return dict(id=profile, label=name, version=version,
                connected=root.is_dir(), config=config.is_file())


def systemd_properties(unit):
    result = subprocess.run(['systemctl', 'show', unit, '--no-pager',
                             '-p', 'ActiveState', '-p', 'SubState', '-p', 'MainPID',
                             '-p', 'ExecMainStartTimestamp', '-p', 'NRestarts'],
                            capture_output=True, text=True, timeout=4)
    return dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)


def active_state(unit):
    return systemd_properties(unit).get('ActiveState', 'unknown')


def flight_command(config_path, request):
    settings = effective_config(load_profile(config_path))
    token = (config_root(config_path) / settings['service']['token_file']).read_text(encoding='utf-8').strip()
    query = urllib.request.Request(
        f"http://127.0.0.1:{settings['service']['port']}/flight-command",
        data=json.dumps(request).encode(),
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(query, timeout=7) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            message = json.load(error).get('error', 'PCB 指令请求失败')
        if error.code == 400:
            raise ValueError(message) from error
        raise RuntimeError(message) from error


def real_flight_telemetry(config_path):
    config = effective_config(load_profile(config_path))
    try:
        token = (config_root(config_path) / config['service']['token_file']).read_text(encoding='utf-8').strip()
        request = urllib.request.Request(
            f"http://127.0.0.1:{config['service']['port']}/telemetry",
            headers={'Authorization': f'Bearer {token}'})
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.load(response)
        if not isinstance(result, dict) or 'state' not in result:
            raise ValueError('调度器遥测响应无效')
        result['task_flight_mode'] = config['flight']['mode']
        return result
    except (OSError, ValueError) as error:
        return dict(enabled=config['flight']['j14']['enabled'], connected=False, state='unavailable',
                    error=str(error), messages={}, task_flight_mode=config['flight']['mode'])


def board_status(config_path):
    config = effective_config(load_profile(config_path))
    device_id = at(config, 'service.device_id', '')
    service = systemd_properties(SCHEDULER_UNIT)
    agent = active_state(AGENT_UNIT)
    socket_path = config_root(config_path) / config['gimbal']['c12']['socket']
    sitl_port = at(config, 'flight.sitl_port', 5763)
    try:
        with socket.create_connection((config['flight']['host'], sitl_port), timeout=1):
            sitl = 'reachable'
    except OSError:
        sitl = 'unreachable'

    device_url = f"http://127.0.0.1:{at(config, 'service.port', 9491)}/device"
    try:
        token = (config_root(config_path) / config['service']['token_file']).read_text(encoding='utf-8').strip()
        request = urllib.request.Request(device_url, headers={'Authorization': f'Bearer {token}'})
        with urllib.request.urlopen(request, timeout=3) as response:
            device = json.load(response)
        api = 'connected' if device.get('device_id') == device_id else 'device-mismatch'
    except (OSError, ValueError, KeyError):
        api = 'unreachable'
        device = {}

    if (BASE / 'pcb/server.py').is_file():
        sources = sorted(path for path in (BASE / 'pcb').rglob('*')
                         if path.suffix in ('.py', '.json'))
        digest = hashlib.sha256()
        for path in sources:
            digest.update(str(path.relative_to(BASE)).encode())
            digest.update(path.read_bytes())
        code_id = digest.hexdigest()[:12]
    else:
        entrypoint = BASE / 'server.py'
        code_id = hashlib.sha256(entrypoint.read_bytes()).hexdigest()[:12] if entrypoint.is_file() else None
    version = subprocess.run([str(BASE / '.venv/bin/python'), '-c',
                              'import platform, pymavlink; print(platform.python_version(), pymavlink.__version__)'],
                            capture_output=True, text=True, timeout=4)
    log_states = []
    for directory in (config_root(config_path) / config['logging']['spool'],
                      Path('/home/neardi/c12-platform/state/pcb-logs')):
        snapshot = directory / 'status.snapshot'
        if snapshot.is_file():
            log_states.append(read_json(snapshot))
    return dict(host=subprocess.run(['hostname'], capture_output=True, text=True, timeout=2).stdout.strip(),
                unit=SCHEDULER_UNIT, service=service, agent=agent,
                device_id=device_id, api=api, reported_device=device.get('device_id'),
                flight_mode=at(config, 'flight.mode'), gimbal_mode=at(config, 'gimbal.mode'),
                listen=f"{at(config, 'service.host')}:{at(config, 'service.port')}",
                runs=at(config, 'service.data'), sitl_port=sitl_port, sitl=sitl,
                socket=str(socket_path), socket_ready=socket_path.exists(),
                code_id=code_id, runtime=version.stdout.strip() if version.returncode == 0 else '不可读取',
                logging=log_states)


def handle(action, profile, payload, local=None):
    if action == 'profiles':
        if local:
            return [dict(id='local', label='PCB 仿真', version='current',
                         connected=local[0].is_dir(), config=local[1] is not None)]
        return [profile_status(key) for key in REAL_PROFILES]
    if local:
        root, config = local
        version = 'current'
    else:
        _, root, config, version = resolve_profile(profile)
    if action == 'runs':
        return list_runs(root)
    if action == 'config':
        return config_view(config, version)[2]
    if action == 'save':
        return save_config(config, version, payload['revision'], payload['changes'])
    if action == 'service':
        if local:
            return dict(source=None, lines=[])
        if profile == 'c12':
            journal = subprocess.run(['journalctl', '-u', SCHEDULER_UNIT,
                                      '-n', '150', '--grep', 'POST|[Ee]rror|[Ff]ail|[Tt]raceback|Started|Stopped',
                                      '--no-pager', '-o', 'short-iso'],
                                     capture_output=True, text=True, timeout=5)
            if journal.returncode and journal.stderr:
                raise RuntimeError('无法读取 PCB 服务日志')
            lines = [line for line in journal.stdout.splitlines() if line != '-- No entries --']
        else:
            lines = tail_lines(config_root(config) / 'server.log', 320, 256 * 1024)
        lines = [line for line in lines if not re.search(r'"GET /(?:runs/|device\b)', line)]
        return dict(source='systemd journal · ' + SCHEDULER_UNIT if profile == 'c12' else 'server.log',
                    lines=lines[-150:])
    if action == 'status':
        return board_status(config)
    if action == 'telemetry_connection':
        settings = effective_config(load_profile(config))
        token = (config_root(config) / settings['service']['token_file']).read_text(encoding='utf-8').strip()
        return dict(port=settings['service']['port'], token=token, flight_mode=settings['flight']['mode'])
    if action == 'flight-command':
        if config is None:
            raise RuntimeError('此实例未配置 J14 飞控通道')
        return flight_command(config, payload)
    if action == 'telemetry':
        if config is None:
            return dict(enabled=False, connected=False, state='disabled', messages={})
        return real_flight_telemetry(config)
    run_id = payload['run_id']
    if not re.fullmatch(RUN_ID, run_id):
        raise ValueError('运行 ID 无效')
    directory = root / run_id
    if action == 'trace':
        if config and config.is_file():
            spool = effective_config(load_profile(config))['logging']['spool']
            spool = config_root(config) / spool
        else:
            spool = root.parent / 'pcb-logs'
        return trace_for(spool, run_id, payload.get('channel', 'all'), payload.get('before'))
    record = read_json(directory / 'run.json')
    if action == 'run':
        return record
    if action == 'photo':
        photo = payload['photo_id']
        if not re.fullmatch(RUN_ID, photo) or not any(entry['capture_id'] == photo for entry in record['photos']):
            raise FileNotFoundError('成片不存在')
        return (directory / (photo + '.jpg')).read_bytes()
    raise KeyError(action)


def main():
    request = json.load(sys.stdin)
    try:
        value = handle(request['action'], request.get('profile'), request.get('payload', {}))
        if isinstance(value, bytes):
            sys.stdout.buffer.write(b'JPG\n' + value)
            return
        result = dict(value=value)
    except FileNotFoundError:
        result = dict(status=404, error='记录或配置文件不存在')
    except ValueError as error:
        result = dict(status=400, error=str(error))
    except RuntimeError as error:
        result = dict(status=409, error=str(error))
    except (OSError, KeyError, TypeError, subprocess.SubprocessError):
        result = dict(status=503, error='PCB 数据暂不可读取')
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode('utf-8'))


if __name__ == '__main__':
    main()

