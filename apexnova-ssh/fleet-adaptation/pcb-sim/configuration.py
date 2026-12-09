"""Configuration for one PCB mission service."""
import json
from pathlib import Path
from types import SimpleNamespace

from arrival import DEFAULT_CONFIG, load_config


def load_service(args):
    max_waypoints, arrival = load_config(args.config)
    defaults_file = DEFAULT_CONFIG.with_name('config.defaults.json')
    if not defaults_file.is_file():
        defaults_file = DEFAULT_CONFIG
    defaults = json.loads(defaults_file.read_text(encoding='utf-8-sig'))
    config = json.loads(args.config.read_text(encoding='utf-8-sig'))

    def section(name):
        current = config.get(name, {})
        if not isinstance(current, dict):
            raise ValueError(f'{name} 须为 JSON 对象')
        return defaults[name] | current

    def port(value, name):
        if type(value) is not int or not 1 <= value <= 65535:
            raise ValueError(f'{name} 须为 1 至 65535 之间的整数')
        return value

    service, flight, gimbal = (section(name) for name in ('service', 'flight', 'gimbal'))
    for name, options in (('flight', flight), ('gimbal', gimbal)):
        if options['mode'] not in ('simulation', 'real'):
            raise ValueError(f'{name}.mode 须为 simulation 或 real')

    directory = args.config.resolve().parent
    device = args.device or service['device_id']
    data = args.data or directory / service['data']
    token_file = args.token_file or directory / service['token_file']
    host = args.host or service['host']
    http_port = port(args.port if args.port is not None else service['port'], 'service.port')
    if not isinstance(device, str) or not device:
        raise ValueError('service.device_id 须填写设备编号')

    logging = section('logging')
    for field, low, high in (('window_ms', 100, 10000), ('queue_limit', 16, 65536),
                             ('max_spool_bytes', 65536, 1073741824), ('batch_size', 1, 100),
                             ('upload_timeout_s', 1, 60)):
        value = logging[field]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f'logging.{field} 须为 {low} 至 {high} 的整数')
    if logging['clock_status'] not in ('UNKNOWN', 'SYNCED', 'UNSYNCED'):
        raise ValueError('logging.clock_status 无效')
    if logging['upload_url'] and (not logging['upload_url'].startswith(('http://', 'https://'))
                                  or not logging['auth_device_id']):
        raise ValueError('PCB 日志上传须配置 HTTP(S) 地址和设备认证 ID')
    if logging['sitl_telemetry_port'] is not None:
        if flight['mode'] != 'simulation':
            raise ValueError('被动 SITL 日志入口仅用于仿真飞行')
        port(logging['sitl_telemetry_port'], 'logging.sitl_telemetry_port')
    logging['spool'] = directory / logging['spool']
    logging['device_token_file'] = directory / logging['device_token_file']

    vehicle = dict(device_id=device, home=flight.get('home'))
    sitl_port = None
    if flight['mode'] == 'simulation':
        max_heartbeat_age = flight['heartbeat_max_age_s']
        if type(max_heartbeat_age) not in (int, float) or not 3 <= max_heartbeat_age <= 15:
            raise ValueError('flight.heartbeat_max_age_s 须为 3 至 15 秒')
        if not device.startswith('SIM'):
            raise ValueError('仿真飞行须使用 SIM 设备编号')
        runtime_file = args.runtime or directory / flight['runtime_file']
        runtime = json.loads(runtime_file.read_text(encoding='utf-8-sig'))
        vehicle = next((item for item in runtime['vehicles'] if item['device_id'] == device), None)
        if vehicle is None:
            raise ValueError('仿真运行时找不到配置设备')
        sitl_port = port(args.sitl_port if args.sitl_port is not None else flight['sitl_port'],
                         'flight.sitl_port')
        if sitl_port != vehicle['sitl_port'] + 1:
            raise ValueError('任务通道必须使用该设备专用的 SITL 端口')
    elif args.runtime is not None or args.sitl_port is not None:
        raise ValueError('真实飞行配置不能使用 SITL 启动参数')

    if gimbal['mode'] == 'real':
        c12 = defaults['gimbal']['c12'] | gimbal['c12']
        c12['socket'] = directory / c12['socket']
        for axis in ('yaw', 'pitch'):
            limits = c12[axis + '_limits_deg']
            if (not isinstance(limits, list) or len(limits) != 2
                    or any(type(value) not in (int, float) for value in limits)
                    or not -180 <= limits[0] <= limits[1] <= 180):
                raise ValueError(f'gimbal.c12.{axis}_limits_deg 无效')
        for field in ('request_timeout_s', 'confirmation_wait_s', 'capture_wait_s', 'pose_wait_s'):
            value = c12[field]
            maximum = 300 if field == 'capture_wait_s' else 120
            if type(value) not in (int, float) or not 0 < value <= maximum:
                raise ValueError(f'gimbal.c12.{field} 须大于 0 且不超过 {maximum} 秒')
        size = c12['max_image_bytes']
        if type(size) is not int or not 0 < size <= 16 * 1024 * 1024:
            raise ValueError('gimbal.c12.max_image_bytes 须为 1 至 16777216')
        gimbal['c12'] = c12
    if gimbal['mode'] == 'simulation' and flight['mode'] == 'simulation':
        gimbal['gimbal_prefix'] = gimbal.get('gimbal_prefix') or vehicle['gimbal_prefix']
        gimbal['camera_topic'] = gimbal.get('camera_topic') or vehicle['camera_topic']

    return SimpleNamespace(max_waypoints=max_waypoints, arrival=arrival, vehicle=vehicle,
                           flight=flight, gimbal=gimbal, sitl_port=sitl_port, logging=logging,
                           data=data, token_file=token_file, host=host, port=http_port)
