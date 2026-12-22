"""Configuration for one PCB mission service."""
import json
from types import SimpleNamespace

from .arrival import ArrivalConfig
from .config_model import effective_config, load_profile, validate_config, validate_runtime


def load_service(args):
    config = effective_config(load_profile(args.config))
    for key, value in (('device_id', args.device), ('host', args.host), ('port', args.port)):
        if value is not None:
            config['service'][key] = value
    if args.sitl_port is not None:
        config['flight']['sitl_port'] = args.sitl_port
    validate_config(config)
    max_waypoints, arrival = config['max_waypoints'], ArrivalConfig.from_options(config['arrival'])
    service, flight, gimbal = (config[name] for name in ('service', 'flight', 'gimbal'))
    directory = args.config.resolve().parent
    flight['j14']['socket'] = directory / flight['j14']['socket']
    device = service['device_id']
    prime = directory / 'prime.json'
    if prime.exists() and json.loads(prime.read_text(encoding='utf-8'))['device_id'] != device:
        raise ValueError('调度设备编号与 Prime 注册号不一致')
    data = args.data or directory / service['data']
    token_file = args.token_file or directory / service['token_file']
    host = service['host']
    http_port = service['port']
    logging = config['logging']
    logging['spool'] = directory / logging['spool']
    logging['device_token_file'] = directory / logging['device_token_file']

    vehicle = dict(device_id=device, home=flight.get('home'))
    sitl_port = None
    if flight['mode'] == 'simulation':
        runtime_file = args.runtime or directory / flight['runtime_file']
        runtime = json.loads(runtime_file.read_text(encoding='utf-8-sig'))
        sitl_port = args.sitl_port if args.sitl_port is not None else flight['sitl_port']
        vehicle = validate_runtime(config, runtime)
    elif args.runtime is not None or args.sitl_port is not None:
        raise ValueError('真实飞行配置不能使用 SITL 启动参数')

    if gimbal['mode'] == 'real':
        c12 = gimbal['c12']
        c12['socket'] = directory / c12['socket']
        gimbal['c12'] = c12
    if gimbal['mode'] == 'simulation' and flight['mode'] == 'simulation':
        gimbal['gimbal_prefix'] = gimbal.get('gimbal_prefix') or vehicle['gimbal_prefix']
        gimbal['camera_topic'] = gimbal.get('camera_topic') or vehicle['camera_topic']

    return SimpleNamespace(photo_retention=config['photo_retention'], photo_chunk_kib=service['photo_chunk_kib'],
                           max_waypoints=max_waypoints, arrival=arrival, vehicle=vehicle,
                           flight=flight, gimbal=gimbal, sitl_port=sitl_port, logging=logging,
                           data=data, token_file=token_file, host=host, port=http_port, mission=config['mission'],
                           recording=config['recording'])
