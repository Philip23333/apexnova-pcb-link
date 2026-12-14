import base64
import hashlib
import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from pcb.c12 import C12Camera
from pcb.config_model import defaults, LOG_DEFAULTS
from pcb.pcb_log import PcbLog
from pcb.prime_business import PrimeBusiness
from pcb.server import build_registry


class MotorPhotoTestCase(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = defaults()
        config['flight']['mode'] = config['gimbal']['mode'] = 'real'
        config['flight']['j14']['enabled'] = True
        device = 'ANTED1U1CF083F17CFE'
        self.run_id = str(uuid4())
        self.pack = dict(version=1, kind='MOTOR_PHOTO_TEST', device_id=device, run_id=self.run_id,
                         props_removed=True, duration_s=1, throttle_pct=0, issued_at_ms=time.time_ns() // 1000000,
                         steps=[dict(motor=i, device_yaw_deg=yaw, pitch_down_deg=12)
                                for i, yaw in enumerate([-24, 13, -8, 29], 1)])
        self.enterContext(patch.dict(os.environ, PCB_MOTOR_PHOTO_RUN=self.run_id))
        self.enterContext(patch.object(C12Camera, 'check'))
        self.log = PcbLog(device, self.root / 'logs', dict(LOG_DEFAULTS, upload_url='', log_socket=''))
        self.addCleanup(self.log.close)
        self.registry = build_registry(SimpleNamespace(**config, data=self.root, vehicle=dict(device_id=device)), self.log)
        self.prime = PrimeBusiness(dict(device_id=device, key='00' * 32, url='ws://invalid'), 'real')
        self.prime.registry = self.registry
        self.registry.telemetry.command = Mock(return_value=dict(ok=True, msg='COMMAND_ACK', command=209,
            sys=1, comp=1, wire_request_confirmed=True, result=0))
        self.registry.telemetry.snapshot = Mock(return_value=dict(connected=True, values=dict(armed=False)))
        self.registry.cameras.open = self.camera

    def camera(self, directory, event):
        camera = C12Camera.__new__(C12Camera)
        camera.executor = ThreadPoolExecutor(max_workers=1)
        camera.close = camera.executor.shutdown
        camera.event = event
        camera.confirmation_wait_s = 2
        camera.config = self.registry.settings.gimbal['c12']
        def exchange(op, **args):
            if op == 'pose':
                return dict(stable=True, feedback=True, **args['target'])
            if op == 'capture':
                return dict(command_id=1, captured_at='2026-12-14T08:00:00Z')
            return dict(filename=args['capture_id'] + '.jpg', size_bytes=36)
        def fetch(photo):
            image = photo['capture_id'].encode()
            (directory / photo['filename']).write_bytes(image)
            return dict(photo, sha256=hashlib.sha256(image).hexdigest())
        camera.exchange = exchange
        camera.fetch = fetch
        return camera

    def submit(self):
        return self.prime.command(dict(action='pcb.run.submit', request_id='test', run_id=self.run_id,
                                       mission_pack=self.pack))

    def finish(self):
        self.assertEqual(self.submit()['status'], 200)
        deadline = time.monotonic() + 8
        while self.registry.active and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertIsNone(self.registry.active)
        return self.submit()['snapshot']

    def test_four_photos_and_logs(self):
        snapshot = self.finish()
        self.assertEqual(snapshot['status'], 'SUCCEEDED', snapshot['events'][-1])
        self.assertEqual([c.args[0]['motor'] for c in self.registry.telemetry.command.call_args_list], [1, 2, 3, 4])
        self.assertEqual([photo['motor'] for photo in snapshot['photos']], [1, 2, 3, 4])
        for photo in snapshot['photos']:
            chunk = self.prime.photo(dict(run_id=self.run_id, capture_id=photo['capture_id'], offset=0, request_id='t'))
            self.assertEqual(hashlib.sha256(base64.b64decode(chunk['bytes'])).hexdigest(), photo['sha256'])
        self.log.close()
        rows = [row for path in (self.root / 'logs').glob('*.json') for row in json.loads(path.read_bytes())['records']
                if row.get('execution_id') == self.run_id]
        self.assertCountEqual([(row['run_event_id'], row['kind']) for row in rows],
                              [(event['id'], event['type']) for event in snapshot['events']])
        self.snapshot, self.rows = snapshot, rows

    def test_rejection_stops_before_capture(self):
        self.registry.telemetry.command.return_value.update(ok=False, result=1)
        snapshot = self.finish()
        self.assertEqual(snapshot['status'], 'FAILED')
        self.assertEqual(snapshot['photos'], [])
        self.registry.telemetry.command.assert_called_once()

    def test_disabled_expired_or_modified(self):
        with patch.dict(os.environ, PCB_MOTOR_PHOTO_RUN=''):
            self.assertEqual(self.submit()['status'], 400)
        for change in (dict(issued_at_ms=0), dict(throttle_pct=1), dict(flight={}), dict(props_removed=False)):
            with patch.dict(self.pack, change):
                self.assertEqual(self.submit()['status'], 400)
        self.registry.telemetry.command.assert_not_called()
