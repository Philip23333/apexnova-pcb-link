"""Coverage for the PCB adapter selection and camera storage boundary."""
import hashlib
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from pcb.config_model import effective_config
from arrival import DEFAULT_CONFIG
from c12 import C12Camera, device_target
from configuration import load_service
from server import Unavailable, build_registry


class ModesTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.config = effective_config(json.loads(DEFAULT_CONFIG.read_text(encoding='utf-8')))
        self.device = self.config['service']['device_id']
        self.runtime = self.root / 'runtime.json'
        self.runtime.write_text(json.dumps({'vehicles': [{
            'device_id': self.device, 'sysid': 1, 'sitl_port': 5762, 'home': {'lat': 22, 'lon': 108},
            'gimbal_prefix': '/gimbal', 'camera_topic': '/image',
        }]}))
        self.config['flight']['runtime_file'] = 'runtime.json'
        self.config_file = self.root / 'pcb.json'

    def settings(self):
        self.config_file.write_text(json.dumps(self.config))
        return load_service(SimpleNamespace(config=self.config_file, device=None, data=None, token_file=None,
                                            host=None, port=None, runtime=None, sitl_port=None))

    def test_old_arrival_config_and_gazebo_defaults(self):
        for key in ('service', 'flight', 'gimbal'):
            del self.config[key]
        self.config_file.write_text(json.dumps(self.config))
        settings = load_service(SimpleNamespace(config=self.config_file, device=self.device, data=None, token_file=None,
                                                host=None, port=None, runtime=self.runtime, sitl_port=5763))
        self.assertEqual((settings.flight['mode'], settings.gimbal['mode']), ('simulation', 'simulation'))
        self.assertEqual(settings.gimbal['camera_topic'], '/image')

    def test_registered_aircraft_uses_one_id_for_prime_and_sitl(self):
        device = 'ANTED1U1CF083F17CFE'
        prime = self.root / 'prime.json'
        prime.write_text(json.dumps({'device_id': device}))
        with self.assertRaisesRegex(ValueError, 'Prime'):
            self.settings()
        self.config['service']['device_id'] = device
        with self.assertRaisesRegex(ValueError, '运行时'):
            self.settings()
        runtime = json.loads(self.runtime.read_text())
        runtime['vehicles'][0]['device_id'] = device
        self.runtime.write_text(json.dumps(runtime))
        settings = self.settings()
        self.assertEqual(settings.vehicle['device_id'], device)
        self.assertEqual(settings.flight['mode'], 'simulation')

    def test_simulation_only_uses_the_dedicated_sitl_endpoint(self):
        self.config['flight']['sitl_port'] = 5762
        with self.assertRaisesRegex(ValueError, '专用'):
            self.settings()

    def test_real_flight_rejected_before_run_persistence_or_camera_access(self):
        self.config['flight']['mode'] = 'real'
        for gimbal in ('simulation', 'real'):
            with self.subTest(gimbal=gimbal), patch('server.C12Camera.check') as check:
                self.config['gimbal']['mode'] = gimbal
                registry = build_registry(self.settings())
                pack = {'version': 1, 'run_id': str(uuid4()), 'device_id': self.device,
                        'flight': {'takeoff': {'height_m': 2, 'height_ref': 'HOME_RELATIVE'}, 'finish': 'LAND',
                                   'points': [{'id': 'P1', 'lat': 22, 'lon': 108, 'height_m': 2,
                                               'height_ref': 'HOME_RELATIVE', 'speed_mps': 1}]},
                        'payload': {'yaw_ref': 'TRUE_NORTH', 'pitch_convention': 'DOWN_POSITIVE', 'actions': []}}
                with self.assertRaisesRegex(Unavailable, '锁定'):
                    registry.start(pack)
                check.assert_not_called()
                self.assertEqual(list(registry.root.iterdir()), [])

    def test_mixed_mode_checks_c12_capabilities_and_azimuth_before_accepting(self):
        self.config['gimbal']['mode'] = 'real'
        settings = self.settings()
        self.assertEqual(device_target({'yaw_deg': 350, 'pitch_deg': 45}, settings.gimbal['c12']),
                         {'yaw': -10, 'pitch': -45})
        registry = build_registry(settings)
        with patch('server.C12Camera.check', side_effect=OSError('missing socket')) as check:
            with self.assertRaisesRegex(ValueError, '超出设备行程'):
                registry.preflight({'P1': {'yaw_deg': 180, 'pitch_deg': 45}}, {})
            check.assert_not_called()
            with self.assertRaisesRegex(Unavailable, '未就绪'):
                registry.preflight({'P1': {'yaw_deg': 30, 'pitch_deg': 45}}, {})
            check.assert_called_once()


class C12StorageTest(TestCase):
    def test_download_retries_same_confirmed_file_without_second_shutter(self):
        jpeg = b'\xff\xd8image\xff\xd9'
        capture_id = str(uuid4())
        directory = self.enterContext(TemporaryDirectory())
        camera = C12Camera.__new__(C12Camera)
        camera.directory = Path(directory)
        camera.config = {'max_image_bytes': 16 * 1024 * 1024, 'socket': 'socket',
                         'request_timeout_s': 2, 'capture_wait_s': 10}
        camera.event = Mock()
        camera.exchange = Mock(side_effect=[
            {'command_id': capture_id, 'captured_at': '2026-12-09T00:00:00+00:00'},
            {'filename': 'vis_20210101143013743.jpg', 'size_bytes': len(jpeg)},
        ])
        confirmed = camera.capture(capture_id, {'yaw_deg': 30}, {'point': 'P1'})
        self.assertEqual([call.args[0] for call in camera.exchange.call_args_list], ['capture', 'result'])
        self.assertFalse((camera.directory / (capture_id + '.jpg')).exists())
        with patch('c12.negotiate'), patch('c12.socket.AF_UNIX', 1, create=True), patch('c12.socket.socket') as connect, patch.object(
                C12Camera, 'call', side_effect=[RuntimeError('download interrupted'),
                                             {'filename': confirmed['filename'], 'size_bytes': len(jpeg)}]) as call:
            connect.return_value.__enter__.return_value.makefile.return_value.__enter__.return_value = BytesIO(jpeg)
            saved = camera.fetch(confirmed)
            self.assertEqual([entry.args[1] for entry in call.call_args_list], ['read_photo', 'read_photo'])
        self.assertEqual([entry.args[0] for entry in camera.exchange.call_args_list], ['capture', 'result'])
        self.assertEqual([call.args[0] for call in camera.event.call_args_list], ['SHUTTER', 'PHOTO_CONFIRMED'])
        self.assertEqual((camera.directory / (capture_id + '.jpg')).read_bytes(), jpeg)
        self.assertEqual(saved['sha256'], hashlib.sha256(jpeg).hexdigest())
