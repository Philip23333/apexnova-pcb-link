import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from pcb.config_model import effective_config, validate_config
from configuration import load_service
from observer_data import config_view, save_config


class SharedConfigurationTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'pcb.json'
        self.path.write_text(json.dumps({'flight': {'mode': 'real'}, 'gimbal': {'mode': 'real'},
                                         'arrival': {'stable_s': 2}}))

    def test_real_timing_and_retention_overrides(self):
        doc = json.loads(self.path.read_text())
        doc['photo_retention'] = {'keep_days': 12}
        doc['mission'] = {'segment_window_pct': 75}
        self.path.write_text(json.dumps(doc))
        settings = load_service(SimpleNamespace(config=self.path, device=None, data=None, token_file=None,
                                                host=None, port=None, runtime=None, sitl_port=None))
        self.assertEqual(settings.photo_retention, dict(keep_days=12, low_space_pct=10, sweep_interval_s=3600))
        self.assertEqual(settings.mission['segment_window_pct'], 75)
        for group, key, value in [('photo_retention', 'keep_days', 0), ('photo_retention', 'low_space_pct', 101),
                                  ('photo_retention', 'sweep_interval_s', False), ('mission', 'segment_window_pct', 0)]:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                validate_config(effective_config({**doc, group: {key: value}}))
        for key in ('position_max_age_s', 'attitude_max_age_s', 'gps_max_age_s'):
            doc['flight']['timing'] = {key: -1}
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                validate_config(effective_config(doc))

    def test_shutter_retry_config(self):
        from pcb.config_model import load_profile, shutter_retry_options
        example = load_profile(Path(__file__).with_name('c12-agent.example.json'), agent=True)
        self.assertEqual(shutter_retry_options({}), example['shutter_retry'])
        for bad in (None, {'max_retries': True}, {'interval_s': 0}, {'window_s': float('nan')}, {'typo': 3}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'shutter_retry'):
                shutter_retry_options({'shutter_retry': bad})

    def test_sparse_and_complete_configs_have_identical_effective_values(self):
        sparse = json.loads(self.path.read_text())
        complete = effective_config(sparse)
        self.assertEqual(effective_config(complete), complete)
        self.path.write_text(json.dumps(sparse))
        settings = load_service(SimpleNamespace(config=self.path, device=None, data=None, token_file=None,
                                                host=None, port=None, runtime=None, sitl_port=None))
        _, observed, _ = config_view(self.path, 'current')
        self.assertEqual(settings.arrival.stable_s, observed['arrival']['stable_s'])
        self.assertEqual(settings.logging['spool'], self.root / observed['logging']['spool'])

    def test_dashboard_and_service_reject_same_invalid_cross_field_value(self):
        _, _, view = config_view(self.path, 'current')
        with self.assertRaises(ValueError):
            save_config(self.path, 'current', view['revision'], {'arrival.fine_horizontal_tolerance_m': .1})
        doc = effective_config({'arrival': {'fine_horizontal_tolerance_m': .1}})
        with self.assertRaises(ValueError):
            validate_config(doc)

    def test_profile_capabilities_are_preserved(self):
        for version in ('legacy', 'hybrid', 'current'):
            _, _, view = config_view(self.path, version)
            fields = {field['key']: field for field in view['fields']}
            self.assertEqual(fields['logging.batch_size']['enabled'], version == 'current')
            self.assertEqual(fields['arrival.stable_s']['enabled'], version != 'legacy')

    def test_stale_revision_does_not_overwrite_config(self):
        _, _, view = config_view(self.path, 'current')
        self.path.write_text('{"max_waypoints": 40}')
        with self.assertRaises(RuntimeError):
            save_config(self.path, 'current', view['revision'], {'max_waypoints': 30})
        self.assertEqual(json.loads(self.path.read_text()), {'max_waypoints': 40})

    def test_hybrid_connections_and_complete_arrival_save(self):
        _, _, view = config_view(self.path, 'hybrid')
        self.assertIn('service.host', {field['key'] for field in view['connection']})
        save_config(self.path, 'hybrid', view['revision'], {'arrival.stable_s': 3})
        self.assertEqual(set(json.loads(self.path.read_text())['arrival']), set(effective_config({})['arrival']))

    def test_cli_overrides_are_validated_after_merging(self):
        self.path.write_text('{"service":{"port":0},"flight":{"mode":"real"}}')
        args = SimpleNamespace(config=self.path, device=None, data=None, token_file=None,
                               host=None, port=9492, runtime=None, sitl_port=None)
        self.assertEqual(load_service(args).port, 9492)
        args.port = 0
        with self.assertRaises(ValueError):
            load_service(args)

    def test_ssh_bootstrap_runs_without_remote_modules(self):
        import base64
        import subprocess
        import sys
        from tools.diagnostics import remote_source
        source = base64.b64decode(remote_source()).decode()
        with TemporaryDirectory() as directory:
            request = json.dumps({'action': 'profiles'}).encode()
            result = subprocess.run([sys.executable, '-B', '-c',
                                     'import json,sys;exec(json.loads(sys.stdin.buffer.readline()))'],
                                    input=json.dumps(source).encode() + b'\n' + request,
                                    capture_output=True, cwd=directory, check=True)
        self.assertEqual(json.loads(result.stdout)['value'][0]['id'], 'c12')

    def test_remote_photo_channel_preserves_all_bytes(self):
        import ast
        import base64
        import subprocess
        import sys
        from tools.diagnostics import remote_source
        root = self.root / 'runs'
        run_id = '11111111-1111-1111-1111-111111111111'
        photo_id = '22222222-2222-2222-2222-222222222222'
        directory = root / run_id
        directory.mkdir(parents=True)
        jpeg = b'\xff\xd8raw\n\x00\xff\xd9'
        (directory / (photo_id + '.jpg')).write_bytes(jpeg)
        (directory / 'run.json').write_text(json.dumps({'photos': [{'capture_id': photo_id}]}))
        source = base64.b64decode(remote_source()).decode()
        replacement = f"value = handle(request['action'], request.get('profile'), request.get('payload', {{}}), (Path({str(root)!r}), None))"
        tree = ast.parse(source)
        observer = tree.body[-1].value.args[0]
        observer.value = observer.value.replace(
            "value = handle(request['action'], request.get('profile'), request.get('payload', {}))", replacement)
        source = ast.unparse(tree)
        request = json.dumps({'action': 'photo', 'payload': {'run_id': run_id, 'photo_id': photo_id}}).encode()
        output = subprocess.run([sys.executable, '-B', '-c',
                                 'import json,sys;exec(json.loads(sys.stdin.buffer.readline()))'],
                                input=json.dumps(source).encode() + b'\n' + request,
                                capture_output=True, check=True).stdout
        self.assertEqual(output, b'JPG\n' + jpeg)

    def test_logging_overrides_and_revision_cover_both_files(self):
        log = self.root / 'logging.json'
        doc = json.loads(self.path.read_text())
        doc['logging'] = {'batch_size': 12, 'window_ms': 700}
        self.path.write_text(json.dumps(doc))
        log.write_text('{"batch_size": 17, "_说明_batch_size": "单批上限"}', encoding='utf-8')
        _, effective, view = config_view(self.path, 'current')
        self.assertEqual(effective['logging']['batch_size'], 17)
        self.assertEqual(effective['logging']['window_ms'], 700)
        log.write_text('{"batch_size": 18}')
        with self.assertRaises(RuntimeError):
            save_config(self.path, 'current', view['revision'], {'max_waypoints': 40})
        revision = config_view(self.path, 'current')[2]['revision']
        save_config(self.path, 'current', revision, {'logging.batch_size': 23, 'max_waypoints': 40})
        self.assertEqual(json.loads(log.read_text()), {'batch_size': 23})
        self.assertEqual(json.loads(self.path.read_text())['logging'], doc['logging'])
        args = SimpleNamespace(config=self.path, device=None, data=None, token_file=None,
                               host=None, port=None, runtime=None, sitl_port=None)
        settings = load_service(args)
        self.assertEqual((settings.max_waypoints, settings.logging['batch_size']), (40, 23))

    def test_bad_logging_limit_prevents_both_writes(self):
        original = self.path.read_bytes()
        revision = config_view(self.path, 'current')[2]['revision']
        with self.assertRaisesRegex(ValueError, 'group_max_batches'):
            save_config(self.path, 'current', revision, {'logging.group_max_batches': 33, 'max_waypoints': 40})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse((self.root / 'logging.json').exists())

    def test_all_default_fields_have_chinese_notes_and_numeric_bounds(self):
        from pcb.config_model import FIELDS, exclusive_bounds
        notes = {}

        def collect(obj, prefix):
            for key, value in obj.items():
                if key.startswith('_说明_'):
                    continue
                if isinstance(value, dict) and value:
                    collect(value, prefix + key + '.')
                else:
                    notes[prefix + key] = obj['_说明_' + key]
                    self.assertRegex(notes[prefix + key], '[一-龥]')

        package = Path(__file__).parent / 'pcb'
        for module in ('task-scheduler', 'waypoint-execution', 'scheduler-logging'):
            collect(json.loads((package / f'presets/{module}.json').read_text(encoding='utf-8')),
                    'logging.' if module == 'scheduler-logging' else '')
        for key, _, unit, low, high, integer, _ in FIELDS:
            if key.startswith(('photo_retention.', 'recording.')):  # Legacy-only settings.
                continue
            name = key.rsplit('.', 1)[0] if key.endswith(('.0', '.1')) else key
            lower, upper = exclusive_bounds(key, integer)
            left = '(' if lower else '['
            right = ')' if high is None or upper else ']'
            bounds = f'{left}{low}, {high if high is not None else "+∞"}{right} {unit}'.rstrip()
            self.assertIn(bounds, notes[name], key)
