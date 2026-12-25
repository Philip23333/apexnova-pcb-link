"""Configuration for one PCB mission service."""
import copy
import json
from types import SimpleNamespace

from . import media_storage
from .arrival import ArrivalConfig
from .config_model import (PRIME_FILE, config_root, effective_config, load_profile, merge, read_options,
                           split_options, split_profile, validate_config, validate_runtime, without_notes)


def load_service(args, documents=None):
    profile = args.config.resolve()
    config = effective_config(load_profile(profile) if documents is None else split_options(documents))
    for key, value in (('device_id', args.device), ('host', args.host), ('port', args.port)):
        if value is not None:
            config['service'][key] = value
    if args.sitl_port is not None:
        config['flight']['sitl_port'] = args.sitl_port
    unified = config.get('media_storage')
    if unified is not None:
        media_storage.configuration(unified)
        if not split_profile(profile):
            config['recording'] = merge(config['recording'], unified.get('recording', {}))
    validate_config(config)
    effective = copy.deepcopy(config) if documents is not None else None
    max_waypoints, arrival = config['max_waypoints'], ArrivalConfig.from_options(config['arrival'])
    service, flight, gimbal = (config[name] for name in ('service', 'flight', 'gimbal'))
    directory = config_root(profile)
    flight['j14']['socket'] = directory / flight['j14']['socket']
    device = service['device_id']
    prime_path = profile.with_name(PRIME_FILE if split_profile(profile) else 'prime.json')
    if documents is None:
        prime = read_options(prime_path) if prime_path.exists() else None
    else:
        prime = without_notes(documents[PRIME_FILE]) if PRIME_FILE in documents else None
    if prime is not None and prime['device_id'] != device:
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

    if effective is not None:
        effective['service'].update(data=str(args.data) if args.data is not None else effective['service']['data'],
                                    token_file=str(args.token_file) if args.token_file is not None else
                                    effective['service']['token_file'])
        if args.runtime is not None:
            effective['flight']['runtime_file'] = str(args.runtime)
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
                           recording=config['recording'], media_storage=unified, prime=prime, effective=effective)
