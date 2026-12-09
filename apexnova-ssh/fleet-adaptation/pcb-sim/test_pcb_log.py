import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

from pcb_log import PcbLog


class PcbLogTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.config = dict(window_ms=10000, queue_limit=20, max_spool_bytes=1_000_000,
                           batch_size=100, clock_status='SYNCED', upload_url='')

    def test_window_preserves_gps_instances_and_latest_sample(self):
        log = PcbLog('SIM1', self.directory, self.config)
        for instance, value in [(1, 10), (2, 15), (1, 20)]:
            log.record('sitl', 'TELEMETRY', 'RX', {'instance': instance, 'value': value}, group=(232, instance))
        log.record('mission', 'ARRIVED', 'LOCAL', {'point': 'P1'}, event_id=4)
        log.close()
        records = [record for path in self.directory.glob('*.json') for record in json.loads(path.read_bytes())['records']]
        samples = {record['data']['instance']: record['data'] for record in records if record['kind'] == 'TELEMETRY'}
        self.assertEqual((samples[1]['count'], samples[1]['value']), (2, 20))
        self.assertEqual((samples[2]['count'], samples[2]['value']), (1, 15))
        self.assertEqual(next(record for record in records if record['kind'] == 'ARRIVED')['run_event_id'], 4)

    def test_wrong_ack_retains_exact_old_batch_after_restart(self):
        initial = PcbLog('SIM1', self.directory, self.config)
        initial.record('mission', 'SHUTTER', 'LOCAL', {'point': 'P1'}, raw=b'\xff\x00')
        initial.close()
        path = next(self.directory.glob('*.json'))
        original = path.read_bytes()
        batch = json.loads(original)
        log = PcbLog('SIM1', self.directory, self.config)
        self.addCleanup(log.close)
        self.config.update(upload_url='http://127.0.0.1/settings', auth_device_id='test', upload_timeout_s=2)
        log.credential = 'test'
        log.http = MagicMock()
        response = log.http.open.return_value.__enter__.return_value
        response.read.return_value = b'{}'
        with self.assertRaisesRegex(RuntimeError, '确认不匹配'):
            log.upload_once()
        self.assertEqual(path.read_bytes(), original)
        response.read.return_value = json.dumps(dict(batch_id=batch['batch_id'], device_id='SIM1',
                                                     session_id=initial.session, accepted_count=1)).encode()
        self.assertTrue(log.upload_once())
        self.assertFalse(path.exists())
        self.assertNotEqual(log.session, initial.session)
