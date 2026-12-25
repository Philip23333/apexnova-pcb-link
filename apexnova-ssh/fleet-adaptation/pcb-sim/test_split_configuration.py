import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from pcb.configuration import load_service
from pcb.config_model import (LOGGING_FILE, MEDIA_FILE, PRIME_FILE, SCHEDULER_FILE, SOURCE_FILE,
                              WAYPOINT_FILE, read_options)
from tools.migrate_scheduler_config import migrate
from tools.observer_data import config_view, save_config

EXAMPLES = Path(__file__).parent / 'conf/examples/c12'


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def load(path):
    return load_service(SimpleNamespace(config=path, device=None, data=None, token_file=None,
                                        host=None, port=None, runtime=None, sitl_port=None))


class SplitConfigurationTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.old = self.root / 'config.json'
        self.new = self.root / 'conf' / SCHEDULER_FILE
        self.media = read_options(EXAMPLES / MEDIA_FILE)
        self.media['recording']['rtsp_url'] = 'rtsp://127.0.0.1:8554/video'
        self.profile = dict(service=dict(device_id='C12-TEST', data='runs-c12', token_file='private/token'),
                            flight=dict(mode='real', j14=dict(socket='j14.sock')),
                            gimbal=dict(mode='real', c12=dict(socket='gimbal.sock')),
                            arrival=dict(stable_s=2), max_waypoints=30, mission=dict(segment_window_pct=80),
                            logging=dict(window_ms=700, batch_size=13, spool='spool-c12'),
                            media_storage=self.media)
        write(self.old, self.profile)
        write(self.root / 'logging.json', {'batch_size': 17})
        write(self.root / 'prime.json', {'device_id': 'C12-TEST', 'key': '01' * 32,
                                        'url': 'wss://prime.example.invalid', 'business': True,
                                        'log_socket': '/run/example/log.sock'})

    def stage(self):
        migrate(self.old, self.new.parent)

    def test_migration_preserves_settings_and_runtime_paths(self):
        before = load(self.old)
        originals = {path: path.read_bytes() for path in self.root.iterdir()}
        self.stage()
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        after = load(self.new)
        self.assertEqual({k: v for k, v in vars(after).items() if k != 'media_storage'},
                         {k: v for k, v in vars(before).items() if k != 'media_storage'})
        self.assertEqual(after.media_storage, {**before.media_storage, 'recording':
                                               {k: before.recording[k] for k in ('segment_s', 'start_wait_s')}})
        self.assertNotIn('rtsp_url', read_options(self.new.with_name(MEDIA_FILE))['recording'])
        migrated = json.loads(self.new.with_name(MEDIA_FILE).read_text(encoding='utf-8'))
        self.assertIn('_说明_total_quota_gb', migrated)
        self.assertIn('_说明_key', json.loads(self.new.with_name(PRIME_FILE).read_text(encoding='utf-8')))
        self.assertEqual(after.data, self.root / 'runs-c12')
        self.assertEqual(after.logging['batch_size'], 17)
        with self.assertRaises(FileExistsError):
            self.stage()

    def test_split_excludes_legacy_and_rejects_missing_or_misplaced_source(self):
        self.stage()
        logging = self.new.with_name(LOGGING_FILE)
        logging.unlink()
        write(logging.with_name('logging.json'), {'batch_size': 88})
        self.assertNotEqual(load(self.new).logging['batch_size'], 88)
        source = self.new.with_name(SOURCE_FILE)
        write(source, {'rtsp_url': ''})
        self.assertEqual(load(self.new).recording['rtsp_url'], '')
        write(source, {})
        with self.assertRaisesRegex(ValueError, 'rtsp_url'):
            load(self.new)
        source.unlink()
        with self.assertRaises(FileNotFoundError):
            load(self.new)
        media = self.new.with_name(MEDIA_FILE)
        write(media, self.media)
        with self.assertRaisesRegex(ValueError, 'recording'):
            load(self.new)

    def test_migration_rejects_real_configuration_without_existing_media_policy(self):
        del self.profile['media_storage']
        write(self.old, self.profile)
        with self.assertRaisesRegex(ValueError, '统一媒体策略'):
            self.stage()
        self.assertFalse(self.new.parent.exists())

    def test_diagnostic_edits_write_to_each_module(self):
        self.stage()
        revision = config_view(self.new, 'current')[2]['revision']
        source = self.new.with_name(SOURCE_FILE)
        write(source, {'rtsp_url': ''})
        with self.assertRaises(RuntimeError):
            save_config(self.new, 'current', revision, {'max_waypoints': 35})
        revision = config_view(self.new, 'current')[2]['revision']
        save_config(self.new, 'current', revision, {'max_waypoints': 35, 'logging.batch_size': 20, 'service.port': 9500})
        self.assertEqual(read_options(self.new.with_name(WAYPOINT_FILE))['max_waypoints'], 35)
        self.assertEqual(read_options(self.new.with_name(LOGGING_FILE))['batch_size'], 20)
        self.assertEqual(read_options(self.new)['service']['port'], 9500)
        self.assertNotIn('max_waypoints', read_options(self.new))
        self.assertEqual(load(self.new).max_waypoints, 35)
