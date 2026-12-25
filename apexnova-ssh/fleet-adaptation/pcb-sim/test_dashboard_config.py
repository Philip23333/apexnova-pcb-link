import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from pcb import config_model as model
from pcb.configuration import load_service
from pcb.dashboard_config import ConfigConflict, DashboardConfig, decode, load_modules
from pcb.prime_business import PrimeBusiness
from pcb.server import build_registry


class DashboardConfigTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        conf = root / 'conf'
        conf.mkdir()
        profile = conf / model.SCHEDULER_FILE
        profile.write_text('{"flight":{"mode":"real"},"gimbal":{"mode":"real"}}')
        source = Path(__file__).resolve().parent / 'conf/examples/c12'
        for name in (model.MEDIA_FILE, model.SOURCE_FILE, model.PRIME_FILE):
            contents = json.loads((source / name).read_text(encoding='utf-8'))
            if name == model.MEDIA_FILE:
                contents['directory'] = 'task-media'
            if name == model.PRIME_FILE:
                contents['device_id'] = model.defaults()['service']['device_id']
                contents['key'] = '01' * 32
            (conf / name).write_text(json.dumps(contents), encoding='utf-8')
        self.args = SimpleNamespace(config=profile, data=None, token_file=None, runtime=None, sitl_port=None,
                                    device=None, host=None, port=None)
        self.manager = self.manager_from_disk()
        self.registry = self.manager.registry
        self.tenant, self.actor = str(uuid4()), str(uuid4())

    def manager_from_disk(self):
        files = load_modules(self.args.config)
        registry = build_registry(load_service(self.args, decode(files)))
        return DashboardConfig(self.args, registry, files)

    def command(self, module=None, changes=None, **extra):
        return dict(operation_id=str(uuid4()), tenant=self.tenant, actor=self.actor, version=self.manager.version,
                    module=module, changes=changes, **extra)

    def test_observation_is_grouped_and_never_returns_the_prime_key(self):
        view = self.manager.view(self.tenant)
        self.assertEqual(len(view['groups']), 6)
        self.assertNotIn('01' * 32, json.dumps(view))
        prime = next(group for group in view['groups'] if group['file'] == model.PRIME_FILE)
        self.assertTrue(all(not field['editable'] for field in prime['fields']))

    def test_hot_apply_is_durable_idempotent_and_reversible(self):
        before = self.registry.max_waypoints
        request = self.command(model.WAYPOINT_FILE, {'max_waypoints': 35, 'arrival.stable_s': 3})
        result = self.manager.apply(request)
        self.assertEqual(self.registry.max_waypoints, 35)
        self.assertEqual(self.registry.arrival.stable_s, 3)
        self.assertEqual(self.manager.apply(request), result)
        restarted = self.manager_from_disk()
        self.assertEqual(restarted.registry.max_waypoints, 35)
        self.assertEqual(restarted.status(self.tenant, self.actor, result['id']), result)
        self.assertEqual(restarted.status(self.tenant, str(uuid4()), result['id'])['state'], 'UNKNOWN')
        rollback = self.command(rollback=result['id'])
        self.manager.apply(rollback)
        self.assertEqual(self.registry.max_waypoints, before)
        self.assertEqual(self.manager_from_disk().registry.max_waypoints, before)

    def test_active_task_stale_revision_and_invalid_media_are_rejected(self):
        request = self.command(model.WAYPOINT_FILE, {'max_waypoints': 25})
        self.registry.active = 'current-task'
        with self.assertRaisesRegex(ConfigConflict, '任务执行中'):
            self.manager.apply(request)
        self.registry.active = None
        self.manager.apply(self.command(model.WAYPOINT_FILE, {'max_waypoints': 30}))
        with self.assertRaisesRegex(ConfigConflict, '版本'):
            self.manager.apply(request)
        version = self.manager.version
        with self.assertRaisesRegex(ValueError, '配额'):
            self.manager.apply(self.command(model.MEDIA_FILE, {'video_quota_gb': 40}))
        with self.assertRaisesRegex(ValueError, 'total_quota_gb'):
            self.manager.apply(self.command(model.MEDIA_FILE, {'total_quota_gb': 1e308}))
        self.assertEqual(self.manager.version, version)
        self.assertEqual(self.registry.media_storage.keep_days, 7)
        self.manager.apply(self.command(model.MEDIA_FILE, {'keep_days': 5, 'sweep_interval_s': 3600}))
        self.assertEqual(self.registry.media_storage.keep_days, 5)
        self.assertEqual(self.registry.media_storage.interval, 3600)

    def test_log_window_hot_update_preserves_shared_settings(self):
        self.registry.journal = object()
        running_mapping = self.registry.settings.logging
        self.manager.apply(self.command(model.LOGGING_FILE, {'window_ms': 500, 'batch_size': 60}))
        self.assertIs(self.registry.settings.logging, running_mapping)
        self.assertEqual((running_mapping['window_ms'], running_mapping['batch_size']), (500, 60))
        self.assertEqual(self.manager_from_disk().registry.settings.logging['window_ms'], 500)

    def test_stream_changes_use_board_probe_and_restrict_local_address(self):
        with patch('pcb.dashboard_config.subprocess.run') as run:
            with self.assertRaisesRegex(ValueError, '本机'):
                self.manager.apply(self.command(model.SOURCE_FILE, {'rtsp_url': 'rtsp://other.invalid/video'}))
            run.assert_not_called()
            run.return_value = SimpleNamespace(returncode=0, stdout=b'hevc')
            url = 'rtsp://127.0.0.1:8554/alternate'
            self.manager.apply(self.command(model.SOURCE_FILE, {'rtsp_url': url}))
            self.assertEqual(self.registry.settings.recording['rtsp_url'], url)
            self.assertIn(url, run.call_args.args[0])

    def test_prime_config_request_routes_each_op_and_correlates_its_result(self):
        business = PrimeBusiness(self.registry.settings.prime, 'real')
        business.registry = self.registry
        self.registry.dashboard_config = self.manager

        def request(op, **params):
            request_id = str(uuid4())
            reply = business.command(dict(action='pcb.config.request', op=op, request_id=request_id, **params))
            self.assertEqual((reply['action'], reply['request_id']), ('pcb.config.result', request_id))
            return reply

        view = request('view', tenant=self.tenant)
        self.assertEqual(view['status'], 200)
        self.assertEqual(view['result']['version'], self.manager.version)
        with patch('pcb.dashboard_config.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=b'hevc')):
            probe = request('probe', rtsp_url='rtsp://127.0.0.1:8554/video')
        self.assertEqual((probe['status'], probe['result']['state']), (200, 'READY'))
        apply = request('apply', **self.command(model.WAYPOINT_FILE, {'max_waypoints': 35}))
        self.assertEqual((apply['status'], apply['result']['state']), (200, 'APPLIED'))
        checked = request('status', tenant=self.tenant, actor=self.actor, operation_id=apply['result']['id'])
        self.assertEqual(checked['status'], 200)
        self.assertEqual(checked['result'], apply['result'])
        for invalid in (None, 'unknown'):
            with self.subTest(op=invalid):
                self.assertEqual(request(invalid)['status'], 400)
        self.assertEqual(business.command(dict(action='pcb.config.request', request_id='missing-op'))['status'], 400)
