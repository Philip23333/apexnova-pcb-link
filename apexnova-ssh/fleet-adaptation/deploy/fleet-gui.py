#!/usr/bin/env python3
"""Run independent, read-only Gazebo follow views on the existing server."""
import ctypes
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import time
import xml.etree.ElementTree as ET

DEPLOY = Path('/opt/server-deploy')
WORKSPACE = Path('/home/sim/ardupilot-gazebo')
CACHE = Path('/home/sim/.cache/fleet-view')


def settings(deploy=DEPLOY):
    config = json.loads((deploy / 'fleet-view.json').read_text())
    if config['layout'] not in ('split', 'overview'):
        raise ValueError('layout must be split or overview')
    if type(config['fps']) is not int or not 5 <= config['fps'] <= 30:
        raise ValueError('fps must be an integer in 5..30')
    if type(config['horizontal_fov_deg']) not in (int, float) or not 20 <= config['horizontal_fov_deg'] <= 90:
        raise ValueError('horizontal_fov_deg must be in 20..90')
    offset = config['follow_offset_per_scale_m']
    if (len(offset) != 3 or any(type(x) not in (int, float) or not math.isfinite(x) for x in offset)
            or not 2 <= math.sqrt(sum(x*x for x in offset)) <= 80 or offset[2] < .5):
        raise ValueError('follow offset must have length 2..80m and z >= .5m')
    for key in ('follow_gain', 'track_gain'):
        if type(config[key]) not in (int, float) or not .01 <= config[key] <= 1:
            raise ValueError(key + ' must be .01..1')
    order = config['order']
    if not isinstance(order, list) or any(not isinstance(x, str) for x in order) or len(order) != len(set(order)):
        raise ValueError('order must contain unique vehicle names')
    return config


def screen_size():
    x = ctypes.CDLL('libX11.so.6')
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XDefaultScreen.argtypes = [ctypes.c_void_p]
    x.XDefaultScreen.restype = ctypes.c_int
    x.XDisplayWidth.argtypes = x.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x.XDisplayWidth.restype = x.XDisplayHeight.restype = ctypes.c_int
    x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x.XOpenDisplay(None)
    if not display:
        raise RuntimeError('Desktop display unavailable')
    try:
        screen = x.XDefaultScreen(display)
        return x.XDisplayWidth(display, screen), x.XDisplayHeight(display, screen)
    finally:
        x.XCloseDisplay(display)


def gimbal_view(vehicle, geometry):
    # Consume the existing sensor stream belonging to this aircraft.
    width = min(640, geometry[2] - 48)
    height = round((width - 20) * 3 / 4) + 60
    return {'topic': vehicle['camera_topic'],
            'geometry': [geometry[2] - width - 24, geometry[3] - height - 74, width, height]}


def view_xml(vehicle, config, geometry):
    root = ET.Element('root')
    ET.SubElement(root, 'dialog', name='quick_start', show_again='false')
    window = ET.SubElement(root, 'window')
    for key, value in [('width', geometry[2]), ('height', geometry[3]), ('dialog_on_exit', 'false')]:
        ET.SubElement(window, key).text = str(value)
    ET.SubElement(window, 'style', material_theme='Dark', material_primary='BlueGrey',
                  toolbar_color_dark='#18222e', toolbar_text_color_dark='#e0e8f0')
    menus = ET.SubElement(window, 'menus')
    ET.SubElement(menus, 'drawer', default='false')

    def plugin(filename, title, floating=False):
        p = ET.SubElement(root, 'plugin', filename=filename, name=title)
        gui = ET.SubElement(p, 'gz-gui')
        ET.SubElement(gui, 'title').text = title
        for key, kind, value in [('showTitleBar', 'bool', 'false'),
                                 ('state', 'string', 'floating' if floating else 'docked')]:
            ET.SubElement(gui, 'property', type=kind, key=key).text = value
        if floating:
            for key, value in [('width', 1), ('height', 1), ('x', 0), ('y', 0)]:
                ET.SubElement(gui, 'property', type='double', key=key).text = str(value)
        return p

    scene = plugin('MinimalScene', 'Follow Scene')
    for key, value in [('engine', 'ogre2'), ('scene', 'scene'),
                       ('ambient_light', '.5 .5 .5'), ('background_color', '.72 .79 .86'),
                       ('horizontal_fov', str(math.radians(config['horizontal_fov_deg']))),
                       ('camera_pose', '-12 -12 18 0 .4 .8')]:
        ET.SubElement(scene, key).text = value
    plugin('GzSceneManager', 'Scene Manager', True)
    follow = plugin('FleetFollow', 'Follow Camera', True)
    gui = follow.find('gz-gui')
    for elem in list(gui.findall('property')):
        if elem.get('key') in ('width', 'height', 'x', 'y', 'z'):
            gui.remove(elem)
    for key, value in [('width', min(570, geometry[2]-36)), ('height', 114), ('x', 18), ('y', 18), ('z', 5)]:
        ET.SubElement(gui, 'property', type='double', key=key).text = str(value)
    labels = {'small': ('小型无人机  |  SMALL', '#45b9ff'),
              'medium': ('中型无人机  |  MEDIUM', '#54dc93'),
              'large': ('大型无人机  |  LARGE', '#ffae63')}
    label, color = labels.get(vehicle['type'], (vehicle['name'], '#ffffff'))
    scale = vehicle['scale']
    values = {'vehicle': vehicle['name'], 'target': config.get('target_overrides', {}).get(vehicle['name'], vehicle['model_name']), 'label': label,
              'accent': color, 'offset': ' '.join(str(x*scale) for x in config['follow_offset_per_scale_m']),
              'geometry': ' '.join(map(str, geometry)), 'fps': config['fps'],
              'hfov': math.radians(config['horizontal_fov_deg']),
              'follow_gain': config['follow_gain'], 'track_gain': config['track_gain']}
    for key, value in values.items():
        ET.SubElement(follow, key).text = str(value)
    inset = gimbal_view(vehicle, geometry)
    camera = plugin('ImageDisplay', 'GIMBAL CAMERA | ' + vehicle['name'].upper(), True)
    camera_gui = camera.find('gz-gui')
    camera_gui.find("property[@key='showTitleBar']").text = 'true'
    for elem in list(camera_gui.findall('property')):
        if elem.get('key') in ('width', 'height', 'x', 'y'):
            camera_gui.remove(elem)
    x, y, width, height = inset['geometry']
    for key, value in [('width', width), ('height', height), ('x', x), ('y', y), ('z', 6)]:
        ET.SubElement(camera_gui, 'property', type='double', key=key).text = str(value)
    ET.SubElement(camera_gui, 'property', type='bool', key='resizable').text = 'false'
    ET.SubElement(camera, 'topic').text = inset['topic']
    ET.SubElement(camera, 'topic_picker').text = 'false'
    return '\n'.join(ET.tostring(child, encoding='unicode') for child in root)


def main():
    config = settings()
    if config['layout'] == 'overview':
        os.execvp('gz', ['gz', 'sim', '-g', '-v', '3', '--gui-config', os.environ['SIM_GUI_CONFIG']])
    runtime = json.loads((WORKSPACE/'config/fleet/runtime.json').read_text())
    rank = {name: i for i, name in enumerate(config['order'])}
    vehicles = sorted(runtime['vehicles'], key=lambda v: rank.get(v['name'], len(rank)))
    width, height = screen_size()
    CACHE.mkdir(parents=True, exist_ok=True)
    build = CACHE/'build'
    with (CACHE/'build.log').open('w') as log:
        subprocess.run(['cmake', '-S', str(DEPLOY/'fleet-view'), '-B', str(build), '-DCMAKE_BUILD_TYPE=Release'], stdout=log, stderr=log, check=True)
        subprocess.run(['cmake', '--build', str(build), '-j2'], stdout=log, stderr=log, check=True)
    os.environ['GZ_GUI_PLUGIN_PATH'] = str(build) + ':' + os.environ.get('GZ_GUI_PLUGIN_PATH', '')
    views, processes, logs = [], [], []

    def terminate(signum=None, frame=None):
        for process in processes:
            if process.poll() is None:
                process.terminate()

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        for i, vehicle in enumerate(vehicles):
            left, right = width*i//len(vehicles), width*(i+1)//len(vehicles)
            geometry = [left, 0, right-left, height]
            path = CACHE/(vehicle['name']+'.config')
            path.write_text(view_xml(vehicle, config, geometry))
            log = (CACHE/(vehicle['name']+'.log')).open('w')
            logs.append(log)
            process = subprocess.Popen(['gz', 'sim', '-g', '-v', '3', '--gui-config', str(path)], stdout=log, stderr=log)
            processes.append(process)
            views.append({'name': vehicle['name'], 'model': vehicle['model_name'], 'geometry': geometry,
                          'window_title': 'Fleet View - '+vehicle['name'], 'pid': process.pid,
                          'gimbal_camera': gimbal_view(vehicle, geometry),
                          'follow_offset_m': [x*vehicle['scale'] for x in config['follow_offset_per_scale_m']]})
        (CACHE/'views.json').write_text(json.dumps({'layout': 'split', 'fps_limit': config['fps'], 'screen': [width, height], 'views': views}, indent=2))
        while all(p.poll() is None for p in processes):
            time.sleep(.5)
        failed = [(v['name'], p.returncode) for v, p in zip(views, processes) if p.returncode not in (None, 0)]
        if failed:
            raise RuntimeError('Follow view exited: '+repr(failed))
    finally:
        terminate()
        for process in processes:
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for log in logs:
            log.close()


if __name__ == '__main__':
    main()
