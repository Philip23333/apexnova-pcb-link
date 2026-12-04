#!/usr/bin/env python3
"""Validate, generate and manage an isolated, configurable Gazebo/SITL fleet."""
import argparse
import copy
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'platform-camera'))
from camera_config import normalize_camera

ROOT = Path(os.environ.get('DRONE_DEPLOY_ROOT', '/srv/apexnova/drone-sim'))
WS = ROOT / 'workspace/ardupilot-gazebo'
CONFIG = ROOT / 'deploy/fleet.json'
OUT = WS / 'config/fleet'
CONTAINER_WS = '/home/sim/ardupilot-gazebo'
CORE = 'apexnova-drone-sim'
SCENES = ('runway', 'wildseed')
FOREST_BASE_MODELS = {'axes', 'ground', 'launch_pad', 'pad_h_left', 'pad_h_right', 'pad_h_middle'}
FOREST_SOIL_TEXTURE = ROOT / 'deploy/wildseed-assets/forest-soil.jpg'


def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, text=True, **kwargs)


def atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 'wb' if isinstance(content, bytes) else 'w'
    with tempfile.NamedTemporaryFile(mode=mode, dir=path.parent, delete=False) as f:
        f.write(content)
        temp = Path(f.name)
    os.replace(temp, path)


def finite(value, label, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f'{label} must be a finite number in {low}..{high}')


def validate(config):
    if config.get('version') != 1 or config.get('mode') not in ('single', 'fleet'):
        raise ValueError('version=1 and mode=single|fleet required')
    if config.get('scene', 'runway') not in SCENES:
        raise ValueError('scene must be runway or wildseed')
    home = config['home']
    finite(config['simulation']['physics_hz'], 'physics_hz', 200, 1000)
    finite(config['simulation']['control_hz'], 'control_hz', 50, 400)
    if any(not isinstance(config['simulation'][key], int) for key in ['physics_hz', 'control_hz']):
        raise ValueError('physics_hz and control_hz must be integers')
    if config['simulation']['physics_hz'] < 1.8 * config['simulation']['control_hz']:
        raise ValueError('physics_hz must be at least 1.8 times control_hz for ArduPilot gyro checks')
    finite(config['simulation']['real_time_factor'], 'real_time_factor', .1, 1)
    for key, low, high in [('latitude', -89, 89), ('longitude', -180, 180), ('altitude_m', -500, 10000)]:
        finite(home[key], key, low, high)
    config['camera'] = normalize_camera(config['camera'])
    for name, profile in config['profiles'].items():
        finite(profile['scale'], name + '.scale', .5, 3.5)
        if len(profile['color']) != 4:
            raise ValueError('RGBA requires four values')
        for channel in profile['color']:
            finite(channel, 'color', 0, 1)
    seen = {k: set() for k in ['name', 'device_id', 'instance', 'sysid', 'model_name']}
    enabled = []
    for vehicle in config['vehicles']:
        for key in seen:
            value = vehicle[key]
            if value in seen[key]:
                raise ValueError(f'Duplicate {key}: {value}')
            seen[key].add(value)
        for key in ['name', 'model_name']:
            if not re.fullmatch(r'[a-z][a-z0-9_]*', vehicle[key]):
                raise ValueError(f'Invalid {key}')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', vehicle['device_id']):
            raise ValueError('Invalid device ID')
        for key, low, high in [('instance', 0, 27), ('sysid', 1, 250)]:
            finite(vehicle[key], key, low, high)
            if not isinstance(vehicle[key], int):
                raise ValueError(f'{key} must be integer')
        if vehicle['type'] not in config['profiles']:
            raise ValueError('Unknown vehicle type')
        for key in ('position_m', 'wildseed_position_m'):
            if key == 'wildseed_position_m' and key not in vehicle:
                continue
            if len(vehicle[key]) != 2:
                raise ValueError(f'{key} requires east and north')
            for value in vehicle[key]:
                finite(value, key, -140, 140)
        finite(vehicle['yaw_deg'], 'yaw_deg', -360, 360)
        if not isinstance(vehicle.get('enabled'), bool):
            raise ValueError('enabled must be boolean')
        if vehicle['enabled'] and (config['mode'] == 'fleet' or vehicle['name'] == config['single_vehicle']):
            enabled.append(copy.deepcopy(vehicle))
    if not enabled or len(enabled) > 8:
        raise ValueError('Select 1..8 enabled vehicles')
    tcp = set()
    for vehicle in enabled:
        if config.get('scene') == 'wildseed':
            vehicle['position_m'] = vehicle.get('wildseed_position_m', vehicle['position_m'])
        offset = vehicle['instance'] * 10
        vehicle.update(console_port=5760 + offset, sitl_port=5762 + offset,
                       fdm_port=9002 + offset, ui_port=9461 + offset,
                       camera_health_port=9462 + offset)
        ports = [vehicle['console_port'], vehicle['sitl_port'], 5763 + offset, vehicle['ui_port'], vehicle['camera_health_port']]
        if tcp.intersection(ports):
            raise ValueError('TCP port collision')
        tcp.update(ports)
        vehicle['camera_topic'] = '/simulation/' + ('iris' if vehicle['instance'] == 0 else vehicle['model_name']) + '/camera/image'
        vehicle['gimbal_prefix'] = '/gimbal' if vehicle['instance'] == 0 else '/gimbal/' + vehicle['name']
        scale = config['profiles'][vehicle['type']]['scale']
        vehicle['scale'] = scale
        vehicle['position_z_m'] = .351 * scale / 1.8
        east, north = vehicle['position_m']
        vehicle['home'] = dict(latitude=home['latitude'] + math.degrees(north / 6378137),
                               longitude=home['longitude'] + math.degrees(east / (6378137 * math.cos(math.radians(home['latitude'])))),
                               altitude_m=home['altitude_m'])
        for other in enabled:
            if other is vehicle:
                break
            gap = math.dist(vehicle['position_m'], other['position_m'])
            if gap < .6 * (scale + config['profiles'][other['type']]['scale']):
                raise ValueError('Spawn positions are too close')
    return enabled


def multiply(text, ratio, count=None):
    values = [float(x) for x in text.split()]
    for i in range(len(values) if count is None else min(count, len(values))):
        values[i] *= ratio
    return ' '.join(f'{x:.10g}' for x in values)


def model_xml(path, vehicle, config, uri_names):
    tree = ET.parse(path)
    root = tree.getroot()
    ratio = vehicle['scale'] / 1.8
    for node in root.iter('pose'):
        if node.text:
            node.text = multiply(node.text, ratio, 3)
    for tag in ['.//geometry/mesh/scale', './/geometry/box/size', './/geometry/cylinder/radius',
                './/geometry/cylinder/length', './/geometry/sphere/radius']:
        for node in root.findall(tag):
            node.text = multiply(node.text, ratio)
    for node in root.findall('.//inertia/*'):
        node.text = multiply(node.text, ratio * ratio)
    for node in root.findall('.//include/uri'):
        name = (node.text or '').removeprefix('model://')
        if name in uri_names:
            node.text = 'model://' + uri_names[name]
    for node in root.findall('.//geometry/mesh/uri'):
        # Use existing shared mesh files; never copy or regenerate binary assets.
        for name in uri_names:
            if node.text.startswith('model://' + name + '/'):
                node.text = 'file://' + CONTAINER_WS + '/src/ardupilot_gazebo/models/' + node.text[8:]
    for node in root.findall('.//plugin'):
        if 'ArduPilotPlugin' in node.get('filename', ''):
            node.find('fdm_port_in').text = str(vehicle['fdm_port'])
            # Smaller rotors have less inertia. Keeping the reference torque
            # feedback gain at a fixed physics step makes the zero-speed loop
            # oscillate; preserve its gain/inertia ratio when scaling down.
            for control in node.findall('control'):
                if (control.findtext('type') == 'VELOCITY'
                        and control.findtext('useForce') == '1'
                        and '::rotor_' in control.findtext('jointName', '')):
                    gain = control.find('p_gain')
                    if gain is not None:
                        gain.text = multiply(gain.text, min(1.0, ratio * ratio))
        for command in node.findall('.//cmd_topic'):
            command.text = command.text.replace('/gimbal/', vehicle['gimbal_prefix'] + '/')
            # The device camera owns these joints. Do not let unused flight-controller
            # servo outputs overwrite waypoint camera commands on every physics step.
            command.text = command.text.replace('/cmd_', '/autopilot/cmd_')
        # Gimbal position controllers also use absolute topics.
        for topic in node.findall('.//topic'):
            if topic.text and topic.text.startswith('/gimbal/'):
                topic.text = topic.text.replace('/gimbal/', vehicle['gimbal_prefix'] + '/', 1)
    for link in root.findall('.//link'):
        sensor = link.find('sensor[@type="camera"]')
        if sensor is None:
            continue
        source = config['camera']['source']
        sensor.find('topic').text = vehicle['camera_topic']
        sensor.find('update_rate').text = str(source['fps'])
        sensor.find('camera/image/width').text = str(source['width'])
        sensor.find('camera/image/height').text = str(source['height'])
        sensor.find('camera/visibility_mask').text = str(0x3fffffff ^ (1 << (vehicle['instance'] + 1)))
        if config.get('scene') == 'wildseed':
            segmentation = copy.deepcopy(sensor)
            segmentation.set('name', 'crown_segmentation')
            segmentation.set('type', 'segmentation_camera')
            ET.SubElement(segmentation.find('camera'), 'segmentation_type').text = 'instance'
            segmentation.find('topic').text = vehicle['camera_topic'].removesuffix('/image') + '/crowns'
            link.append(segmentation)
    if path.parent.name == 'gimbal_small_3d':
        state = ET.SubElement(root.find('model'), 'plugin',
                              filename='gz-sim-joint-state-publisher-system',
                              name='gz::sim::systems::JointStatePublisher')
        ET.SubElement(state, 'topic').text = vehicle['gimbal_prefix'] + '/joint_state'
    for flags in root.findall('.//visual/visibility_flags'):
        if flags.text == '2':
            flags.text = str(1 << (vehicle['instance'] + 1))
    for sensor in root.findall('.//sensor[@type="imu"]'):
        sensor.find('update_rate').text = str(config['simulation']['physics_hz'])
    # Color the body primitives and motor visuals; mesh materials remain intact.
    color = ' '.join(str(x) for x in config['profiles'][vehicle['type']]['color'])
    if path.parent.name == 'iris_with_standoffs':
        for visual in root.findall('.//visual'):
            if visual.get('name') in ('base_visual', 'visual') or visual.find('geometry/box') is not None:
                material = visual.find('material')
                if material is None:
                    material = ET.SubElement(visual, 'material')
                for tag in ['ambient', 'diffuse']:
                    node = material.find(tag)
                    if node is None:
                        node = ET.SubElement(material, tag)
                    node.text = color
    ET.indent(tree, space='  ')
    return ET.tostring(root, encoding='unicode')


def wildseed_scene(config):
    if config.get('scene') != 'wildseed':
        return ()
    if not FOREST_SOIL_TEXTURE.is_file():
        raise FileNotFoundError(f'Missing WildSeed soil texture: {FOREST_SOIL_TEXTURE}')
    overlay = OUT / 'wildseed/forest.sdf'
    if not overlay.is_file():
        raise FileNotFoundError(f'Build the WildSeed scene before applying it: {overlay}')
    models = ET.parse(overlay).getroot().findall('world/model')
    if not models:
        raise ValueError(f'No WildSeed models in {overlay}')
    for resource in (uri for model in models for uri in model.findall('.//mesh/uri')):
        uri = resource.text.removeprefix('model://')
        if not (OUT / 'models' / uri).is_file():
            raise FileNotFoundError(f'Missing WildSeed asset: {resource.text}')
    return models


def place_forest_launch_pad(world, vehicles):
    medium = next((vehicle for vehicle in vehicles if vehicle['name'] == 'medium'), vehicles[0])
    x, y = medium['position_m']
    world.find('model[@name="launch_pad"]/pose').text = f'{x} {y} 0.03 0 0 0'
    # The 0.24 m strokes fit a 2 by 2 m bounding square.
    for name, offset, size in (
        ('pad_h_left', -0.88, '0.24 2 0.01'),
        ('pad_h_right', 0.88, '0.24 2 0.01'),
        ('pad_h_middle', 0, '1.52 0.24 0.01'),
    ):
        piece = world.find(f'model[@name="{name}"]')
        piece.find('pose').text = f'{x + offset:.6f} {y} 0.05 0 0 0'
        piece.find('.//box/size').text = size


def apply_forest_materials(world):
    scene = world.find('scene')
    scene.find('shadows').text = 'true'
    sun = world.find('light[@name="sun"]')
    sun.find('cast_shadows').text = 'true'
    sun.find('direction').text = '-0.75 0.25 -0.60'
    if scene.find('sky') is None:
        ET.SubElement(scene, 'sky')  # Ogre 2 uses its bundled skybox.dds.

    ground = world.find('model[@name="ground"]/link/visual')
    geometry = ground.find('geometry')
    box = geometry.find('box')
    width, depth, height = map(float, box.findtext('size').split())
    x, y, z = width / 2, depth / 2, height / 2
    atomic(OUT / 'models/wildseed/forest-ground.obj',
           f'v {-x} {-y} {z}\nv {x} {-y} {z}\nv {x} {y} {z}\nv {-x} {y} {z}\n'
           'vt 0 0\nvt 1 0\nvt 1 1\nvt 0 1\n'
           'vn 0 0 1\nf 1/1/1 2/2/1 3/3/1\nf 1/1/1 3/3/1 4/4/1\n')
    atomic(OUT / 'models/wildseed/forest-soil.jpg', FOREST_SOIL_TEXTURE.read_bytes())
    geometry.remove(box)
    ET.SubElement(ET.SubElement(geometry, 'mesh'), 'uri').text = 'model://wildseed/forest-ground.obj'
    material = ground.find('material')
    material.find('ambient').text = '0.8 0.8 0.8 1'
    material.find('diffuse').text = '1 1 1 1'
    metal = ET.SubElement(ET.SubElement(material, 'pbr'), 'metal')
    ET.SubElement(metal, 'albedo_map').text = 'model://wildseed/forest-soil.jpg'
    ET.SubElement(metal, 'metalness').text = '0'
    ET.SubElement(metal, 'roughness').text = '1'


def generate(config_path=CONFIG):
    config = json.loads(Path(config_path).read_text())
    vehicles = validate(config)
    base = WS / 'config/lightweight-camera'
    world = ET.parse(base / 'iris_lightweight.sdf')
    w = world.getroot().find('world')
    for tag, key in [('latitude_deg', 'latitude'), ('longitude_deg', 'longitude'), ('elevation', 'altitude_m')]:
        w.find('spherical_coordinates/' + tag).text = str(config['home'][key])
    w.find('physics/max_step_size').text = str(1 / config['simulation']['physics_hz'])
    w.find('physics/real_time_factor').text = str(config['simulation']['real_time_factor'])
    for node in list(w.findall('include')):
        if node.findtext('uri') == 'model://iris_with_gimbal':
            w.remove(node)
    forest = wildseed_scene(config)
    if forest:
        for model in w.findall('model'):
            if model.get('name') not in FOREST_BASE_MODELS:
                w.remove(model)
        apply_forest_materials(w)
        place_forest_launch_pad(w, vehicles)
        w.extend(forest)
    original_adapter = json.loads((ROOT / 'vkfly-sitl-adapter/config.json').read_text())
    original_camera = json.loads((ROOT / 'platform-camera/camera-config.json').read_text())
    for vehicle in vehicles:
        uris = {name: f'fleet_{vehicle["name"]}_{name}' for name in ['iris_with_gimbal', 'iris_with_standoffs', 'gimbal_small_3d']}
        for name, uri in uris.items():
            directory = OUT / 'models' / uri
            atomic(directory / 'model.sdf', model_xml(base / 'models' / name / 'model.sdf', vehicle, config, uris))
            atomic(directory / 'model.config', f'<model><name>{uri}</name><version>1</version><sdf version="1.9">model.sdf</sdf></model>\n')
        node = ET.SubElement(w, 'include')
        ET.SubElement(node, 'uri').text = 'model://' + uris['iris_with_gimbal']
        ET.SubElement(node, 'name').text = vehicle['model_name']
        ET.SubElement(node, 'pose', degrees='true').text = ' '.join(map(str, [*vehicle['position_m'], vehicle['position_z_m'], 0, 0, vehicle['yaw_deg']]))
        adapter = {**original_adapter, 'device_id': vehicle['device_id'], 'sitl_host': '127.0.0.1',
                   'sitl_port': vehicle['sitl_port'], 'sitl_system_id': vehicle['sysid'],
                   'console_port': vehicle['console_port'], 'ui_port': vehicle['ui_port'],
                   'home': vehicle['home'], 'vehicle_type': vehicle['type'], 'vehicle_name': vehicle['name']}
        atomic(ROOT / 'vkfly-sitl-adapter/fleet' / (vehicle['name'] + '.json'), json.dumps(adapter, indent=2) + '\n')
        camera = {k: original_camera[k] for k in ['channel', 'relayUrl']}
        camera['deviceId'] = vehicle['device_id']
        stream = config['camera']['stream']
        camera.update(width=stream['width'], height=stream['height'], fps=stream['fps'],
                      deviceName='ApexNova SIM ' + vehicle['type'])
        atomic(ROOT / 'vkfly-sitl-adapter/fleet' / (vehicle['name'] + '-camera.json'), json.dumps(camera, indent=2) + '\n')
    ET.indent(world, space='  ')
    atomic(OUT / 'world.sdf', ET.tostring(world.getroot(), encoding='unicode'))
    # GUI config has several top-level elements, so parse it inside a wrapper.
    gui_text = (base / 'gui.config').read_text()
    gui = ET.fromstring('<root>' + re.sub(r'<\?xml.*?\?>', '', gui_text) + '</root>')
    for plugin in list(gui.findall('plugin')):
        if plugin.get('filename') == 'ImageDisplay':
            gui.remove(plugin)
    # One selected image panel avoids rendering all three images twice on the desktop.
    panel = ET.SubElement(gui, 'plugin', filename='ImageDisplay', name='Fleet Camera')
    props = ET.SubElement(panel, 'gz-gui')
    ET.SubElement(props, 'title').text = 'Fleet camera - select another vehicle topic to switch'
    for kind, key, value in [('string', 'state', 'floating'), ('double', 'width', '640'), ('double', 'height', '480'), ('double', 'z', '2')]:
        ET.SubElement(props, 'property', type=kind, key=key).text = value
    anchors = ET.SubElement(props, 'anchors', target='3D View')
    ET.SubElement(anchors, 'line', own='right', target='right')
    ET.SubElement(anchors, 'line', own='bottom', target='bottom')
    ET.SubElement(panel, 'topic').text = vehicles[0]['camera_topic']
    atomic(OUT / 'gui.config', '\n'.join(ET.tostring(x, encoding='unicode') for x in gui))
    runtime = {'version': 1, 'mode': config['mode'], 'simulation': config['simulation'], 'camera': config['camera'], 'vehicles': vehicles}
    if forest:
        runtime['scene'] = 'wildseed'
    atomic(OUT / 'runtime.json', json.dumps(runtime, indent=2) + '\n')
    atomic(ROOT / 'vkfly-sitl-adapter/fleet/runtime.json', json.dumps(runtime, indent=2) + '\n')
    atomic(OUT / 'origin.json', json.dumps(config['home']) + '\n')
    atomic(OUT / 'simulation.parm', f'SCHED_LOOP_RATE {config["simulation"]["control_hz"]}\n')
    atomic(OUT / 'runtime.env', f'export SIM_WORLD={CONTAINER_WS}/config/fleet/world.sdf\n'
           f'export SIM_GUI_CONFIG={CONTAINER_WS}/config/fleet/gui.config\n'
           f'export GZ_SIM_RESOURCE_PATH={CONTAINER_WS}/config/fleet/models:$GZ_SIM_RESOURCE_PATH\n')
    print(json.dumps(runtime, indent=2))
    return runtime


def adapter_name(vehicle):
    return 'apexnova-drone-relay-adapter' + ('' if vehicle['instance'] == 0 else '-' + vehicle['name'])


def docker_exists(name):
    return subprocess.run(['docker', 'inspect', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def adapter_containers():
    names = run(['docker', 'ps', '-a', '--format', '{{.Names}}'], capture_output=True).stdout.splitlines()
    # Include disabled vehicles when stopping or changing mode.
    return [n for n in names if n == 'apexnova-drone-relay-adapter' or n.startswith('apexnova-drone-relay-adapter-')]


def stop():
    # No model reload while a vehicle is armed or telemetry is unavailable.
    assert_disarmed()
    run(['systemctl', '--user', 'stop', 'apexnova-drone-camera.service'])
    for name in adapter_containers():
        run(['docker', 'stop', '-t', '10', name], stdout=subprocess.DEVNULL)
    run(['bash', ROOT / 'deploy/desktop.sh', 'stop'])
    run(['docker', 'exec', CORE, 'bash', CONTAINER_WS + '/scripts/sim.sh', 'stop'])


def assert_disarmed():
    for name in adapter_containers():
        if run(['docker', 'inspect', '--format', '{{.State.Running}}', name], capture_output=True).stdout.strip() != 'true':
            continue
        js = '''const fs=await import('node:fs');const path=process.env.SIM_CONFIG_FILE||'/work/config.json';const c=JSON.parse(fs.readFileSync(path));const d=await(await fetch('http://127.0.0.1:'+c.ui_port+'/api/state')).json();if(!d.backend?.connected||d.state?.payload?.armed!==false||!d.state?.payload?.freshness?.HEARTBEAT?.fresh)process.exit(3);'''
        run(['docker', 'exec', name, 'node', '--input-type=module', '-e', js])


def start_adapters(runtime):
    for vehicle in runtime['vehicles']:
        name = adapter_name(vehicle)
        if not docker_exists(name):
            run(['docker', 'run', '-d', '--name', name, '--restart=no', '--init', '--cpus=1', '--memory=512m',
                 '--label', 'apexnova.purpose=drone-fleet-adapter', '--network=container:' + CORE,
                 '-e', 'SIM_CONFIG_FILE=/work/fleet/' + vehicle['name'] + '.json',
                 '--mount', f'type=bind,src={ROOT}/vkfly-sitl-adapter,dst=/work', '-w', '/work',
                 'node:24-alpine', 'node', 'start-server-adapter.mjs'], stdout=subprocess.DEVNULL)
        else:
            run(['docker', 'start', name], stdout=subprocess.DEVNULL)


def apply(desktop=False):
    # Validate everything before stopping the working deployment.
    config = json.loads(CONFIG.read_text())
    validate(config)
    wildseed_scene(config)
    media_config = ROOT / 'platform-camera/device-media-config.json'
    if media_config.exists():
        record_dir = Path(json.loads(media_config.read_text())['record_dir'])
        for manifest in record_dir.glob('*/manifest.json'):
            state = json.loads(manifest.read_text())
            if state['status'] in ('PREPARING', 'RECORDING'):
                raise RuntimeError(f'Finish device media run {state["runId"]} before applying fleet configuration')
    if run(['docker', 'inspect', '--format', '{{.State.Running}}', CORE], capture_output=True).stdout.strip() != 'true':
        run(['docker', 'start', CORE], stdout=subprocess.DEVNULL)
    stop()
    # Migrate the existing medium vehicle's persistent parameters and mission.
    # New vehicles start with their own clean EEPROM and flight logs.
    state_dir = OUT / 'state/medium'
    latest = WS / 'run/latest.txt'
    if not state_dir.exists() and latest.exists():
        old_run = Path(latest.read_text().strip().replace(CONTAINER_WS, str(WS), 1))
        state_dir.mkdir(parents=True)
        for name in ['eeprom.bin', 'terrain']:
            source = old_run / name
            if source.is_dir():
                shutil.copytree(source, state_dir / name)
            elif source.is_file():
                shutil.copy2(source, state_dir / name)
    runtime = generate()
    # The legacy adapter keeps its name and default config path for existing tools.
    for vehicle in runtime['vehicles']:
        if vehicle['instance'] == 0:
            generated = ROOT / 'vkfly-sitl-adapter/fleet' / (vehicle['name'] + '.json')
            atomic(ROOT / 'vkfly-sitl-adapter/config.json', generated.read_text())
    run(['docker', 'exec', CORE, 'bash', CONTAINER_WS + '/scripts/sim.sh', 'start', '--no-gui'])
    start_adapters(runtime)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        states = status(quiet=True)
        if len(states) == len(runtime['vehicles']) and all(s.get('connected') and s.get('relay_connected') and s.get('heartbeat_fresh') for s in states):
            break
        time.sleep(2)
    else:
        raise RuntimeError('Fleet startup did not become ready; inspect fleet status and per-vehicle logs')
    run(['systemctl', '--user', 'restart', 'apexnova-drone-camera.service'])
    if (Path.home() / '.local/opt/apexnova-screensaver/drone-watch/drone-watch.py').exists():
        run(['systemctl', '--user', 'try-restart', 'apexnova-drone-screen-wake.service'])
    if desktop:
        run(['bash', ROOT / 'deploy/desktop.sh', 'start'])
    status()


def start(desktop=False):
    if run(['docker', 'inspect', '--format', '{{.State.Running}}', CORE], capture_output=True).stdout.strip() != 'true':
        run(['docker', 'start', CORE], stdout=subprocess.DEVNULL)
    result = run(['docker', 'exec', CORE, 'bash', CONTAINER_WS + '/scripts/sim.sh', 'status'], capture_output=True)
    processes = json.loads(result.stdout)
    if processes and all(value.get('alive') for value in processes.values()):
        runtime = json.loads((OUT / 'runtime.json').read_text())
        start_adapters(runtime)
        run(['systemctl', '--user', 'start', 'apexnova-drone-camera.service'])
        if desktop:
            run(['bash', ROOT / 'deploy/desktop.sh', 'start'])
        status()
    elif any(value.get('alive') for value in processes.values()):
        raise RuntimeError('Partial simulation failure; use apply to recover the complete fleet')
    else:
        apply(desktop)


def status(quiet=False):
    runtime = json.loads((OUT / 'runtime.json').read_text())
    states = []
    for vehicle in runtime['vehicles']:
        js = '''const d=await(await fetch('http://127.0.0.1:%d/api/state')).json();const p=d.state?.payload||{};console.log(JSON.stringify({connected:d.backend?.connected,relay_connected:d.relay?.connected,discovered:d.relay?.device_discovered,heartbeat_fresh:p.freshness?.HEARTBEAT?.fresh,armed:p.armed,mode:p.flight_mode,position:p.position,system_id:d.config.sitl_system_id}));''' % vehicle['ui_port']
        result = subprocess.run(['docker', 'exec', adapter_name(vehicle), 'node', '--input-type=module', '-e', js], capture_output=True, text=True)
        try:
            state = json.loads(result.stdout) if result.returncode == 0 else {'connected': False, 'error': result.stderr[-200:]}
        except ValueError:
            state = {'connected': False, 'error': 'Invalid status response'}
        states.append({'name': vehicle['name'], 'type': vehicle['type'], 'device_id': vehicle['device_id'], **state})
    if not quiet:
        print(json.dumps({'mode': runtime['mode'], 'scene': runtime.get('scene', 'runway'), 'vehicles': states}, indent=2))
    return states


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['validate', 'generate', 'apply', 'start', 'status', 'stop'])
    parser.add_argument('--desktop', action='store_true')
    args = parser.parse_args()
    if args.action == 'validate':
        print(json.dumps(validate(json.loads(CONFIG.read_text())), indent=2))
    elif args.action == 'generate':
        assert_disarmed()
        result = run(['docker', 'exec', CORE, 'bash', CONTAINER_WS + '/scripts/sim.sh', 'status'], capture_output=True)
        if any(value.get('alive') for value in json.loads(result.stdout).values()):
            raise RuntimeError('Use apply to regenerate configuration while a simulation is running')
        generate()
    elif args.action == 'apply':
        apply(args.desktop)
    elif args.action == 'start':
        start(args.desktop)
    elif args.action == 'status':
        status()
    else:
        stop()


if __name__ == '__main__':
    import fcntl
    with (ROOT / 'deploy/fleet.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        main()
