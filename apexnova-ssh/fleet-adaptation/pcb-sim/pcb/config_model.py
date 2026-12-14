"""Effective configuration and numeric constraints shared by service and tools."""
import json
import math
from importlib.resources import files

DEFAULTS_FILE = files(__package__).joinpath('defaults.json')


FIELD_DEFINITIONS = [
    ('flight.j14.request_timeout_s', 'J14 状态请求超时', 's', 0.1, 5, False),
    ('flight.j14.max_age_s', 'J14 遥测新鲜度上限', 's', 0.1, 30, False),
    ('max_waypoints', '任务航点上限', '个', 1, 100, True),
    ('arrival.horizontal_tolerance_m', '到点水平容差', 'm', 0, None, False),
    ('arrival.height_tolerance_m', '到点高度容差', 'm', 0, None, False),
    ('arrival.horizontal_speed_mps', '停稳水平速度上限', 'm/s', 0, None, False),
    ('arrival.vertical_speed_mps', '停稳垂直速度上限', 'm/s', 0, None, False),
    ('arrival.stable_s', '连续停稳时间', 's', 0, None, False),
    ('arrival.fine_horizontal_tolerance_m', '微调水平外圈容差', 'm', 0, None, False),
    ('arrival.fine_height_tolerance_m', '微调高度外圈容差', 'm', 0, None, False),
    ('arrival.fine_speed_mps', '微调速度', 'm/s', 0, None, False),
    ('arrival.max_fine_adjustments', '单点微调轮数上限', '次', 1, None, True),
    ('arrival.max_attempts', '单点指点次数上限', '次', 1, None, True),
    ('service.port', '任务 HTTP 端口', '', 1, 65535, True),
    ('flight.sitl_port', '任务 SITL 端口', '', 1, 65535, True),
    ('flight.heartbeat_max_age_s', '等待飞控心跳上限', 's', 3, 15, False),
    ('gimbal.c12.north_offset_deg', 'C12 真北偏移', '°', 0, 360, False),
    ('gimbal.c12.yaw_limits_deg.0', 'C12 航向下限', '°', -180, 180, False),
    ('gimbal.c12.yaw_limits_deg.1', 'C12 航向上限', '°', -180, 180, False),
    ('gimbal.c12.pitch_limits_deg.0', 'C12 俯仰下限', '°', -180, 180, False),
    ('gimbal.c12.pitch_limits_deg.1', 'C12 俯仰上限', '°', -180, 180, False),
    ('gimbal.c12.request_timeout_s', 'C12 请求超时', 's', 0, 120, False),
    ('gimbal.c12.confirmation_wait_s', 'C12 确认成片等待', 's', 0, 120, False),
    ('gimbal.c12.capture_wait_s', 'C12 原图回传等待', 's', 0, 300, False),
    ('gimbal.c12.pose_wait_s', 'C12 姿态等待', 's', 0, 120, False),
    ('gimbal.c12.max_image_bytes', 'C12 单张原图上限', 'B', 1, 16777216, True),
    ('logging.window_ms', '遥测采样窗口', 'ms', 100, 10000, True),
    ('logging.status_interval_s', '日志缓存状态上报间隔', 's', 1, 3600, False),
    ('logging.sitl_telemetry_port', '旁路 SITL 采集端口', '', 1, 65535, True),
    ('logging.queue_limit', '内存日志队列上限', '条', 16, 65536, True),
    ('logging.max_spool_bytes', '待上传日志空间上限', 'B', 65536, 1073741824, True),
    ('logging.batch_size', '单批日志上限', '条', 1, 100, True),
    ('logging.upload_timeout_s', '日志上传超时', 's', 1, 60, True),
    ('flight.source_system', 'MAVLink 源系统 ID', '', 1, 255, True),
    ('flight.source_component', 'MAVLink 源组件 ID', '', 1, 255, True),
    ('gimbal.c12.download_attempts', '原图下载尝试次数', '次', 1, 10, True),
    ('gimbal.c12.exposure_reply_max_s', '曝光回执时间上限', 's', 0.001, 10, False),
    ('gimbal.pose_wait_s', '仿真姿态等待', 's', 0.001, 120, False),
    ('gimbal.confirmation_wait_s', '仿真成片确认等待', 's', 0.001, 120, False),
    ('gimbal.start_wait_s', '仿真相机启动等待', 's', 0.001, 120, False),
    ('gimbal.stop_wait_s', '仿真相机退出等待', 's', 0.001, 120, False),
    ('logging.observer_max_bytes', '观测日志文件上限', 'B', 65536, 1073741824, True),
    ('logging.upload_retry_min_s', '日志重试初始等待', 's', 0.01, 300, False),
    ('logging.upload_retry_max_s', '日志重试最大等待', 's', 0.01, 3600, False),
    ('flight.timing.heartbeat_period_s', '飞控心跳发送间隔', 's', 0.001, 3600, False),
    ('flight.timing.message_max_age_s', '通用遥测新鲜度', 's', 0.001, 3600, False),
    ('flight.timing.position_max_age_s', '位置遥测新鲜度', 's', 0.001, 3600, False),
    ('flight.timing.gps_max_age_s', 'GPS 遥测新鲜度', 's', 0.001, 3600, False),
    ('flight.timing.attitude_max_age_s', '飞控姿态新鲜度', 's', 0.001, 3600, False),
    ('flight.timing.ack_wait_s', '飞控指令应答等待', 's', 0.001, 3600, False),
    ('flight.timing.position_wait_s', '飞控定位等待', 's', 0.001, 3600, False),
    ('flight.timing.mode_wait_s', '飞控模式切换等待', 's', 0.001, 3600, False),
    ('flight.timing.arm_wait_s', '飞控解锁等待', 's', 0.001, 3600, False),
    ('flight.timing.takeoff_min_wait_s', '起飞最小等待', 's', 0.001, 3600, False),
    ('flight.timing.takeoff_seconds_per_m', '起飞每米等待', 's', 0.001, 3600, False),
    ('flight.timing.finish_mode_wait_s', '收尾模式切换等待', 's', 0.001, 3600, False),
    ('flight.timing.land_wait_s', '落地等待', 's', 0.001, 3600, False),
    ('mission.pose_request_wait_s', '姿态请求等待', 's', 0.001, 3600, False),
    ('mission.segment_pose_wait_s', '航段姿态等待', 's', 0.001, 3600, False),
    ('mission.exposure_position_max_age_s', '曝光位置匹配时差', 's', 0.001, 3600, False),
    ('mission.initial_position_wait_s', '指点前定位等待', 's', 0.001, 3600, False),
    ('mission.review_min_s', '到点复核最小等待', 's', 0.001, 3600, False),
    ('mission.review_stable_margin_s', '复核停稳余量', 's', 0.001, 3600, False),
    ('mission.review_travel_margin_s', '复核航行余量', 's', 0.001, 3600, False),
    ('mission.target_min_wait_s', '单点指点最小等待', 's', 0.001, 3600, False),
    ('mission.reposition_ack_wait_s', '指点应答复核等待', 's', 0.001, 3600, False),
    ('gimbal.simulation.joint_max_age_s', '仿真关节新鲜度', 's', 0.001, 120, False),
    ('gimbal.simulation.stable_s', '仿真云台稳定时间', 's', 0.001, 120, False),
    ('gimbal.simulation.frame_wait_s', '仿真快门后画面等待', 's', 0.001, 120, False),
    ('flight.message_intervals_us.33', '消息 33 间隔', 'µs', 1000, 10000000, True),
    ('flight.message_intervals_us.30', '消息 30 间隔', 'µs', 1000, 10000000, True),
    ('flight.message_intervals_us.245', '消息 245 间隔', 'µs', 1000, 10000000, True),
    ('flight.message_intervals_us.24', '消息 24 间隔', 'µs', 1000, 10000000, True),
]

def supported(key, version):
    if version == 'legacy':
        return key == 'max_waypoints'
    if version == 'hybrid':
        return (key == 'max_waypoints' or key.startswith('arrival.')
                or key in {'service.host', 'service.port', 'service.device_id', 'service.data',
                           'flight.runtime_file', 'flight.sitl_port', 'flight.heartbeat_max_age_s',
                           'gimbal.python', 'gimbal.gimbal_prefix', 'gimbal.camera_topic'}
                or key.startswith('gimbal.c12.') and key not in {'gimbal.c12.confirmation_wait_s',
                    'gimbal.c12.download_attempts', 'gimbal.c12.exposure_reply_max_s'})
    return True


def merge(defaults, overrides):
    return {**defaults, **{
        key: merge(defaults.get(key, {}), value) if isinstance(defaults.get(key), dict)
        and isinstance(value, dict) else value
        for key, value in overrides.items()
    }}



def defaults():
    if '_BUNDLED_DEFAULTS' in globals():
        return json.loads(_BUNDLED_DEFAULTS)
    return json.loads(DEFAULTS_FILE.read_text(encoding='utf-8-sig'))


def effective_config(overrides, version='current'):
    if version not in ('legacy', 'hybrid', 'current'):
        raise ValueError('未知 PCB 配置版本')
    if not isinstance(overrides, dict):
        raise ValueError('PCB 配置须为 JSON 对象')
    baseline = defaults()
    if version == 'legacy':
        baseline['service']['host'] = '0.0.0.0'
    return merge(baseline, overrides)


def at(doc, key, fallback=None):
    try:
        for piece in key.split('.'):
            doc = doc[int(piece)] if isinstance(doc, list) else doc[piece]
        return doc
    except (KeyError, IndexError, TypeError):
        return fallback


def field_active(key, doc, version):
    if not supported(key, version):
        return False
    if key.startswith('flight.j14.'):
        return at(doc, 'flight.j14.enabled') is True
    if key.startswith('gimbal.c12.'):
        return at(doc, 'gimbal.mode') == 'real'
    if key.startswith('gimbal.simulation.') or key in {'gimbal.pose_wait_s', 'gimbal.confirmation_wait_s', 'gimbal.start_wait_s', 'gimbal.stop_wait_s'}:
        return at(doc, 'gimbal.mode') == 'simulation'
    if key.startswith('flight.'):
        return at(doc, 'flight.mode') == 'simulation'
    return True


def validate_number(key, value, low, high, integer, default):
    if value is None and default is None:
        return
    types = (int,) if integer else (int, float)
    if type(value) not in types or not math.isfinite(value):
        raise ValueError(f'{key} 须填写有限数值')
    exclusive_low = (key.startswith('arrival.') and not integer
                     or key.endswith(('_wait_s', 'request_timeout_s')))
    if value < low or value == low and exclusive_low:
        raise ValueError(f'{key} 低于允许范围')
    if high is not None and (value > high or value == high and key.endswith('north_offset_deg')):
        raise ValueError(f'{key} 超出允许范围')


def validate_runtime(doc, runtime):
    device = doc['service']['device_id']
    vehicle = next((item for item in runtime['vehicles'] if item['device_id'] == device), None)
    if vehicle is None:
        raise ValueError('仿真运行时找不到配置设备')
    if doc['flight']['sitl_port'] != vehicle['sitl_port'] + 1:
        raise ValueError('任务通道必须使用该设备专用的 SITL 端口')
    return vehicle


def validate_arrival(options):
    if not isinstance(options, dict):
        raise ValueError('arrival 须为 JSON 对象')
    for key, _, _, low, high, integer, default in FIELDS:
        if key.startswith('arrival.'):
            validate_number(key, at({'arrival': options}, key), low, high, integer, default)
    for axis in ('horizontal', 'height'):
        if options[f'fine_{axis}_tolerance_m'] < options[f'{axis}_tolerance_m']:
            raise ValueError('微调外圈容差须不小于对应的到点容差')


def validate_logging(logging):
    for field, default in [('idle_window_ms', 5000), ('flush_ms', 2000)]:
        validate_number('logging.' + field, logging.get(field, default), 100, 10000, True, default)
    windows = logging.get('message_windows_ms', {})
    if not isinstance(windows, dict):
        raise ValueError('logging.message_windows_ms 须为消息类型与窗口长度的对象')
    for name, width in windows.items():
        if not isinstance(name, str) or not name or len(name) > 64:
            raise ValueError('日志窗口消息类型无效')
        validate_number('logging.message_windows_ms.' + name, width, 100, 10000, True, 1000)
    for key, _, _, low, high, integer, default in FIELDS:
        if key.startswith('logging.'):
            validate_number(key, at({'logging': logging}, key), low, high, integer, default)
    if logging['upload_retry_max_s'] < logging['upload_retry_min_s']:
        raise ValueError('日志最大重试等待须不小于初始等待')
    if logging['clock_status'] not in ('UNKNOWN', 'SYNCED', 'UNSYNCED'):
        raise ValueError('logging.clock_status 无效')
    if logging['upload_url'] and (not logging['upload_url'].startswith(('http://', 'https://'))
                                  or not logging['auth_device_id']):
        raise ValueError('PCB 日志上传须配置 HTTP(S) 地址和设备认证 ID')


def validate_config(doc, version='current'):
    if version != 'legacy':
        for name in ('service', 'flight', 'gimbal', 'logging', 'arrival', 'mission'):
            if not isinstance(doc.get(name), dict):
                raise ValueError(f'{name} 须为 JSON 对象')
        for name in ('flight', 'gimbal'):
            if doc[name]['mode'] not in ('simulation', 'real'):
                raise ValueError(f'{name}.mode 须为 simulation 或 real')
    if doc['gimbal']['mode'] == 'real' and not isinstance(doc['gimbal'].get('c12'), dict):
        raise ValueError('gimbal.c12 须为 JSON 对象')
    if doc['gimbal']['mode'] == 'simulation' and not isinstance(doc['gimbal'].get('simulation'), dict):
        raise ValueError('gimbal.simulation 须为 JSON 对象')
    if doc['flight']['mode'] == 'simulation':
        for name in ('timing', 'message_intervals_us'):
            if not isinstance(doc['flight'].get(name), dict):
                raise ValueError(f'flight.{name} 须为 JSON 对象')
    j14 = doc['flight'].get('j14')
    if not isinstance(j14, dict) or type(j14.get('enabled')) is not bool:
        raise ValueError('flight.j14.enabled 须为布尔值')
    if not isinstance(j14.get('socket'), str) or not j14['socket']:
        raise ValueError('flight.j14.socket 须填写本地 Socket 路径')
    for key, _, _, low, high, integer, default in FIELDS:
        if not key.startswith(('arrival.', 'logging.')) and field_active(key, doc, version):
            validate_number(key, at(doc, key), low, high, integer, default)
    if version == 'legacy':
        return
    validate_arrival(doc['arrival'])
    if doc['gimbal']['mode'] == 'real':
        c12 = doc['gimbal']['c12']
        for axis in ('yaw', 'pitch'):
            limits = c12[axis + '_limits_deg']
            if not isinstance(limits, list) or len(limits) != 2 or limits[0] > limits[1]:
                raise ValueError('C12 行程下限须不大于上限')
    if not isinstance(doc['service'].get('device_id'), str) or not doc['service']['device_id']:
        raise ValueError('service.device_id 须填写设备编号')
    if doc['gimbal']['mode'] == 'simulation' and (not isinstance(doc['gimbal'].get('python'), str)
                                                 or not doc['gimbal']['python']):
        raise ValueError('gimbal.python 须填写仿真解释器')
    logging = doc['logging']
    if version == 'current':
        validate_logging(logging)

    if not isinstance(doc['flight'].get('host'), str) or not doc['flight']['host']:
        raise ValueError('flight.host 须填写连接地址')
    if logging['sitl_telemetry_port'] is not None and doc['flight']['mode'] != 'simulation':
        raise ValueError('被动 SITL 日志入口仅用于仿真飞行')


_PACKAGE_DEFAULTS = defaults()
FIELDS = [(*definition, at(_PACKAGE_DEFAULTS, definition[0])) for definition in FIELD_DEFINITIONS]
