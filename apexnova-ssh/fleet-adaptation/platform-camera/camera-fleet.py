"""Supervise one independent demand-driven camera worker per active vehicle."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

root = Path('/srv/apexnova/drone-sim')
runtime = root / 'workspace/ardupilot-gazebo/config/fleet/runtime.json'
config = json.loads(runtime.read_text())
children = {}
stopping = False


def shutdown(*_):
    global stopping
    stopping = True


signal.signal(signal.SIGTERM, shutdown)
signal.signal(signal.SIGINT, shutdown)
try:
    while not stopping:
        for vehicle in config['vehicles']:
            child = children.get(vehicle['name'])
            if child is None or child.poll() is not None:
                env = dict(os.environ, FLEET_VEHICLE_JSON=json.dumps({**vehicle, 'camera': config['camera']}))
                children[vehicle['name']] = subprocess.Popen([sys.executable, str(root / 'platform-camera/camera-bridge.py')], env=env)
        time.sleep(2)
finally:
    for child in children.values():
        if child.poll() is None:
            child.terminate()
    deadline = time.monotonic() + 20
    for child in children.values():
        try:
            child.wait(timeout=max(.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
