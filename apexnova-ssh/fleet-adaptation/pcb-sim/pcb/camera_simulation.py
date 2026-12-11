"""Gazebo camera adapter using a serialized subprocess channel."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path


class CameraLink:
    requires_attitude = True
    deferred_media = False
    shutter_event = 'SHUTTER'

    def exposure_time(self, photo):
        return datetime.fromisoformat(photo['captured_at']).timestamp()

    def fetch(self, photo):
        return photo

    def __init__(self, settings, directory):
        self.confirmation_wait_s = settings['confirmation_wait_s']
        self.stop_wait_s = settings['stop_wait_s']
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.process = subprocess.Popen(
            [settings['python'], '-u', str(Path(__file__).resolve().parent.parent / 'payload.py'),
             settings['gimbal_prefix'], settings['camera_topic'], str(directory), json.dumps(settings['simulation'])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            if not self.executor.submit(self.process.stdout.readline).result(settings['start_wait_s']):
                raise RuntimeError('吊舱服务未启动')
        except Exception:
            self.close()
            raise

    def request(self, **request):
        if request['op'] == 'pose' and not request.get('attitude'):
            return None
        self.process.stdin.write(json.dumps(request) + '\n')
        self.process.stdin.flush()
        reply = json.loads(self.process.stdout.readline())
        if 'error' in reply:
            raise RuntimeError(reply['error'])
        return reply['result']

    def close(self):
        self.process.terminate()
        try:
            self.process.wait(self.stop_wait_s)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.executor.shutdown()
