"""Host supervisor for the existing Gazebo camera and cloud RTSP/HLS service."""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from camera_config import normalize_camera, raw_input_args, stream_args

ROOT = Path(__file__).resolve().parent
config = json.loads((ROOT / 'camera-config.json').read_text())
vehicle = json.loads(os.environ.get('FLEET_VEHICLE_JSON', '{}'))
name = vehicle.get('name', 'medium')
control_name = 'apexnova-drone-video-control' + ('' if vehicle.get('instance', 0) == 0 else '-' + name)
reader_marker = '--vehicle=' + name
camera = normalize_camera(vehicle.get('camera'))
source = camera['source']
if vehicle:
    old_id = config['deviceId']
    if old_id not in config['publishUrl']:
        raise RuntimeError('Media publishing URL must contain the original device ID')
    config['publishUrl'] = config['publishUrl'].replace(old_id, vehicle['device_id'])
    config['deviceId'] = vehicle['device_id']
events = queue.Queue()
stop = threading.Event()
state = {'desired': False, 'running': False, 'starts': 0, 'lastError': None,
         'source': source, 'stream': camera['stream']}
reader = encoder = None
signal.signal(signal.SIGTERM, lambda *_: stop.set())
signal.signal(signal.SIGINT, lambda *_: stop.set())


class Status(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/health':
            self.send_error(404)
            return
        body = json.dumps(dict(state)).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def terminate(process):
    if process and process.poll() is None:
        # Each docker-exec client owns a process group; remote reader also exits
        # when the closed FFmpeg pipe raises BrokenPipeError.
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


def stop_video():
    global reader, encoder
    terminate(encoder)
    terminate(reader)
    # Terminating a docker-exec client doesn't terminate its container process.
    # Match this service's exact Python script argument, never a broad process name.
    cleanup = '''import os,signal,time
from pathlib import Path
target=b"/home/sim/ardupilot-gazebo/config/platform-camera/camera-frames.py"
def matches(pid):
 try:
  args=(Path('/proc')/str(pid)/'cmdline').read_bytes().split(b'\\0');return target in args and MARKER in args
 except (FileNotFoundError,PermissionError,ProcessLookupError):return False
pids=[int(p.name) for p in Path('/proc').iterdir() if p.name.isdigit() and matches(int(p.name))]
for pid in pids:
 try:os.kill(pid,signal.SIGTERM)
 except ProcessLookupError:pass
time.sleep(0.2)
for pid in pids:
 if matches(pid):
  try:os.kill(pid,signal.SIGKILL)
  except ProcessLookupError:pass
'''.replace('MARKER', repr(reader_marker.encode()))
    subprocess.run(['docker', 'exec', 'apexnova-drone-sim', 'python3', '-c', cleanup],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    reader = encoder = None
    state['running'] = False


def start_video():
    global reader, encoder
    stop_video()
    # Config contains the already established media-service credentials. It is
    # mode 0600 on the server and never included in health or console output.
    reader = subprocess.Popen([
        'docker', 'exec', '-e', 'GZ_PARTITION=stage-ardupilot-server-20261102',
        '-e', 'GZ_IP=127.0.0.1', '-e', 'CAMERA_TOPIC=' + vehicle.get('camera_topic', '/simulation/iris/camera/image'),
        '-e', 'CAMERA_WIDTH=' + str(source['width']), '-e', 'CAMERA_HEIGHT=' + str(source['height']), 'apexnova-drone-sim',
        'python3', '-u', '/home/sim/ardupilot-gazebo/config/platform-camera/camera-frames.py', reader_marker,
    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    encoder = subprocess.Popen([
        'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
        *raw_input_args(source), *stream_args(camera),
        '-f', 'rtsp', '-rtsp_transport', 'tcp', config['publishUrl'],
    ], stdin=reader.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    reader.stdout.close()
    state.update(running=True, starts=state['starts'] + 1, lastError=None)


def register_events(process):
    for line in process.stdout:
        try:
            events.put(json.loads(line))
        except ValueError:
            continue
    events.put({'type': 'register_process_exited'})


registration = None
control_connected = False
server = ThreadingHTTPServer(('127.0.0.1', int(vehicle.get('camera_health_port', 9462))), Status)
threading.Thread(target=server.serve_forever, daemon=True).start()
retry_after = 0
try:
    stop_video()  # Heal a reader left behind by an interrupted previous supervisor.
    while not stop.is_set():
        if registration is None or registration.poll() is not None:
            # A dedicated companion container can be stopped independently of
            # the MAVLink adapter; it shares only the adapter's installed ws module.
            subprocess.run(['docker', 'stop', '-t', '3', control_name],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            registration = subprocess.Popen([
                'docker', 'run', '--rm', '--init', '--name', control_name,
                '--label', 'apexnova.purpose=drone-video', '--network', 'host',
                '--mount', 'type=bind,src=/srv/apexnova/drone-sim/vkfly-sitl-adapter,dst=/work,readonly',
                'node:24-alpine', 'node',
                '/work/platform-camera/camera-register.mjs', ('/work/fleet/' + name + '-camera.json') if vehicle else '/work/platform-camera/camera-config.json',
            ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)
            threading.Thread(target=register_events, args=(registration,), daemon=True).start()
        try:
            event = events.get(timeout=1)
        except queue.Empty:
            event = {}
        if event.get('type') == 'demand':
            state['desired'] = event['enabled']
        elif event.get('type') == 'registered' and event.get('role') == 'control':
            control_connected = True
        elif event.get('type') in ('control_disconnected', 'register_process_exited'):
            control_connected = False
        if (not state['desired'] or not control_connected) and encoder is not None:
            stop_video()
        if state['desired'] and control_connected:
            if encoder is not None and (encoder.poll() is not None or reader.poll() is not None):
                stop_video()
                state['lastError'] = 'Video transport interrupted; retrying'
                retry_after = time.monotonic() + 3
            if encoder is None and time.monotonic() >= retry_after:
                start_video()
finally:
    subprocess.run(['docker', 'stop', '-t', '3', control_name],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    terminate(registration)
    stop_video()
    server.shutdown()
