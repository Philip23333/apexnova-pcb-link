"""Field metadata for the scheduler configuration page."""
import json
import re
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from . import config_model as model
from .media_storage import MAX_SIZE_GB, MAX_SIZE_GIB

GROUPS = {
    model.SCHEDULER_FILE: '任务调度', model.WAYPOINT_FILE: '航点执行',
    model.MEDIA_FILE: '照片与录像管理', model.SOURCE_FILE: '录像取流',
    model.LOGGING_FILE: '调度日志', model.PRIME_FILE: 'Prime 接入',
}
MODULE_PREFIX = {model.MEDIA_FILE: 'media_storage.', model.SOURCE_FILE: 'recording.',
                 model.LOGGING_FILE: 'logging.'}
SCHEDULER_EDITABLE = {
    'flight.timing.attitude_max_age_s', 'flight.timing.position_max_age_s',
    'flight.timing.gps_max_age_s', 'gimbal.c12.request_timeout_s',
    'gimbal.c12.confirmation_wait_s', 'gimbal.c12.capture_wait_s', 'gimbal.c12.pose_wait_s',
}
WAYPOINT_EDITABLE = {'max_waypoints', 'arrival.', 'mission.'}
MEDIA_EDITABLE = (model.MEDIA_KEYS - {'directory', 'recording'}) | {'recording.segment_s', 'recording.start_wait_s'}
LOG_EDITABLE = {'window_ms', 'idle_window_ms', 'flush_ms', 'batch_size', 'group_max_batches',
                'group_max_bytes', 'upload_retry_min_s', 'upload_retry_max_s'}
NUMERIC = {row[0]: row[1:-1] for row in model.FIELDS}
MEDIA_NUMERIC = {
    'total_quota_gb': ('总目录配额', 'GB', 0, MAX_SIZE_GB, False),
    'photo_quota_gb': ('照片配额', 'GB', 0, MAX_SIZE_GB, False),
    'video_quota_gb': ('录像配额', 'GB', 0, MAX_SIZE_GB, False),
    'min_filesystem_free_gib': ('分区剩余空间保留量', 'GiB', 0, MAX_SIZE_GIB, False),
    'warn_usage_pct': ('占用预警阈值', '%', 0, 100, False),
    'keep_days': ('归档后保留天数', '天', 1, 7, True),
    'sweep_interval_s': ('后台巡检周期', 's', 60, 86400, True),
}
LABELS = {
    'service.host': 'HTTP 监听地址', 'service.device_id': '调度设备编号',
    'service.data': '任务记录目录', 'service.token_file': '任务接口令牌文件',
    'flight.mode': '飞控模式', 'gimbal.mode': '云台模式', 'flight.j14.enabled': '启用 J14 遥测',
    'flight.j14.socket': 'J14 套接字', 'gimbal.c12.socket': '云台代理套接字',
    'gimbal.c12.yaw_limits_deg': '云台航向行程', 'gimbal.c12.pitch_limits_deg': '云台俯仰行程',
    'directory': '任务媒体目录', 'rtsp_url': '任务录像 RTSP 地址',
    'recording.segment_s': '录像分段时长', 'recording.start_wait_s': '录像启动等待',
    'device_id': 'Prime 注册设备编号', 'url': 'Prime 服务地址', 'key': 'Prime 设备密钥',
    'business': 'Prime 业务通道', 'log_socket': '日志转发套接字',
    'device_token_file': '日志设备令牌文件', 'upload_url': '日志上传地址',
}
LOCAL_STREAM = re.compile(r'rtsp://127\.0\.0\.1:8554/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*', re.ASCII)
MISSING = object()


def module_template(name):
    root = files(__package__).joinpath('presets')
    if name in (model.MEDIA_FILE, model.SOURCE_FILE, model.PRIME_FILE):
        root = Path(__file__).resolve().parents[1] / 'conf' / 'examples' / 'c12'
    return json.loads(root.joinpath(name).read_text(encoding='utf-8'))


def note_fields(document, prefix=''):
    for key, value in model.strip_notes(document).items():
        name = prefix + key
        if isinstance(value, dict) and '_说明_' + key not in document and value:
            yield from note_fields(value, name + '.')
        else:
            yield name, document.get('_说明_' + key, '')


def display_value(name, key, value):
    if key == 'key' or key.endswith('token_file'):
        return '已配置' if value else '未配置'
    if key == 'rtsp_url' and value and (not isinstance(value, str) or not LOCAL_STREAM.fullmatch(value)):
        return '已配置'
    if key in {'url', 'upload_url'} and value:
        try:
            address = urlsplit(value)
            return f'{address.scheme}://{address.hostname}' + (f':{address.port}' if address.port else '')
        except ValueError:
            return '已配置'
    return value


def field_spec(name, key, note, effective, args, logging_enabled):
    numeric_key = MODULE_PREFIX.get(name, '') + key
    if name == model.MEDIA_FILE and key.startswith('recording.'):
        numeric_key = key
    spec = (MEDIA_NUMERIC.get(key) if name == model.MEDIA_FILE else None) or NUMERIC.get(numeric_key)
    label = LABELS.get(key) or (spec[0] if spec else re.split('[，。；：]', note, maxsplit=1)[0]) or key
    if name == model.SCHEDULER_FILE:
        editable = key in SCHEDULER_EDITABLE
    elif name == model.WAYPOINT_FILE:
        editable = any(key == rule or rule.endswith('.') and key.startswith(rule) for rule in WAYPOINT_EDITABLE)
    elif name == model.MEDIA_FILE:
        editable = key in MEDIA_EDITABLE
    elif name == model.SOURCE_FILE:
        editable = key == 'rtsp_url'
    else:
        editable = name == model.LOGGING_FILE and logging_enabled and key in LOG_EDITABLE
    cli = {'service.device_id': 'device', 'service.host': 'host', 'service.port': 'port',
           'service.data': 'data', 'service.token_file': 'token_file', 'flight.sitl_port': 'sitl_port',
           'flight.runtime_file': 'runtime'}
    overridden = key in cli and getattr(args, cli[key]) is not None
    simulation = key.startswith(('gimbal.simulation.', 'flight.message_intervals_us.')) or key in {
        'flight.runtime_file', 'flight.sitl_port', 'flight.host', 'sitl_telemetry_port',
        'gimbal.python', 'gimbal.gimbal_prefix', 'gimbal.camera_topic',
        'gimbal.pose_wait_s', 'gimbal.start_wait_s', 'gimbal.stop_wait_s', 'gimbal.confirmation_wait_s',
    }
    active = not simulation or effective['flight']['mode'] == 'simulation'
    if key.startswith('gimbal.c12.'):
        active = effective['gimbal']['mode'] == 'real'
    result = dict(key=key, label=label, description=note, simulation=simulation, command_line=overridden,
                  editable=editable and active and not overridden, kind='text' if spec is None else 'number')
    if spec:
        _, unit, minimum, maximum, integer = spec
        low_open, high_open = model.exclusive_bounds(numeric_key, integer)
        if name == model.MEDIA_FILE and key in MEDIA_NUMERIC:
            low_open = minimum == 0
        result.update(unit=unit, minimum=minimum, maximum=maximum, integer=integer,
                      min_exclusive=low_open, max_exclusive=high_open)
    result['apply'] = ('maintenance' if not result['editable'] else
                       'hot' if name == model.LOGGING_FILE or name == model.MEDIA_FILE and not key.startswith('recording.')
                       else 'next_task')
    return result
