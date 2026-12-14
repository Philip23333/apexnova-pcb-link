import json
import unittest
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from pcb_log import PcbLog
from pcb.log_sampling import WindowSampler


class PcbLogTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.config = dict(window_ms=10000, queue_limit=20, max_spool_bytes=1_000_000,
                           batch_size=100, clock_status='SYNCED', upload_url='')

    def records(self):
        return [row for path in self.directory.glob('*.json') for row in json.loads(path.read_bytes())['records']]

    def test_idle_and_task_windows_preserve_events(self):
        sampler = WindowSampler(1000)
        row = dict(source='sensor', direction='RX', data={}, monotonic_time=100)
        event = dict(row, kind='CHANGE')
        task = dict(row, execution_id='run')
        result = sampler.collect([(row, 'gps'), (task, 'gps'), (event, None)], 1100, False, 5000)
        self.assertEqual(result, [event, task])
        self.assertEqual(task['data']['window_end_ms'], 1000)
        self.assertEqual(sampler.collect([], 5000, False), [row])
        self.assertEqual(row['data']['window_end_ms'], 5000)

    def test_agent_replays_after_bridge_failure(self):
        from pcb.log_bridge import start_bridge, exchange
        path = self.directory / 'forward.sock'
        send = MagicMock(side_effect=[ConnectionError('offline'), [{'accepted_count': 1}]])
        bridge = start_bridge(path, 'SIM1', send)
        self.addCleanup(bridge.close)
        group = [{'device_id': 'SIM1'}]
        with self.assertRaises(ValueError):
            exchange(path, group)
        self.assertEqual(exchange(path, group), [{'accepted_count': 1}])
        self.assertEqual(send.call_count, 2)
        with self.assertRaises(ValueError):
            exchange(path, [{'device_id': 'other'}])
        self.assertEqual(send.call_count, 2)

    def test_uploader_reuses_connection_and_retries_exact_bytes_after_wrong_ack(self):
        requests = []
        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                requests.append((self.client_address, body))
                batch = json.loads(body)
                ack = {} if len(requests) == 1 else dict(
                    batch_id=batch['batch_id'], device_id=batch['device_id'],
                    session_id=batch['session_id'], accepted_count=len(batch['records']))
                result = json.dumps(ack).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(result)))
                self.end_headers()
                self.wfile.write(result)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        log = PcbLog('SIM1', self.directory, self.config, sinks=[])
        log.record('c12', 'COMMAND_FRAME', 'TX', {}, raw=b'command')
        log.close()
        self.config.update(upload_url=f'http://127.0.0.1:{server.server_port}/logs',
                           auth_device_id='SIM1', upload_timeout_s=2)
        with self.assertRaisesRegex(RuntimeError, '确认不匹配'):
            log.upload_once()
        self.assertTrue(log.upload_once())
        log.uploader.http.close()
        self.assertEqual(requests[0], requests[1])

    def test_window_boundaries_latest_timestamp_source_direction_and_empty_windows(self):
        sampler = WindowSampler(1000, {'GPS_INPUT': 500})
        def row(tick, value, source='sitl', direction='RX'):
            return dict(monotonic_time=tick, source=source, direction=direction, kind='TELEMETRY',
                        data=dict(value=value, message_type='GPS_INPUT'), raw_b64=value)
        items = [(row(499, 'latest'), ('gps', 0)), (row(10, 'late-arrival'), ('gps', 0)),
                 (row(500, 'next'), ('gps', 0)), (row(100, 'other', 'j14'), ('gps', 0)),
                 (row(100, 'sent', direction='TX'), ('gps', 0))]
        first = sampler.collect(items, 500, False)
        self.assertEqual(len(first), 3)
        selected = next(item for item in first if item['source'] == 'sitl' and item['direction'] == 'RX')
        self.assertEqual((selected['monotonic_time'], selected['data']['count'], selected['raw_b64']), (499, 2, 'latest'))
        self.assertEqual(selected['data']['window_end_ms'], 500)
        self.assertEqual(sampler.collect([], 1000, False)[0]['data']['value'], 'next')
        self.assertEqual(sampler.collect([], 2000, False), [])

    def test_memory_drop_reports_type_and_time_range(self):
        self.config['queue_limit'] = 1
        with patch('pcb_log.threading.Thread'):
            log = PcbLog('SIM1', self.directory, self.config, sinks=[])
        log.record('sitl', 'TELEMETRY', 'RX', {}, group=('gps',))
        log.record('c12', 'COMMAND_FRAME', 'TX', {}, raw=b'command')
        log.stopping = True
        log.write_loop()
        dropped = next(row for row in self.records() if row['kind'] == 'LOG_DROPPED')['data']
        self.assertEqual((dropped['count'], dropped['source'], dropped['kind']), (1, 'sitl', 'TELEMETRY'))
        self.assertEqual(dropped['reason'], 'memory_queue_full')
        self.assertIn('first_time', dropped)
        self.assertIn('last_monotonic_ms', dropped)

    def test_pressure_limits_diagnostic_samples_and_reclaims_only_telemetry_with_ranges(self):
        self.config['max_spool_bytes'] = 1000
        with patch('pcb_log.threading.Thread'):
            log = PcbLog('SIM1', self.directory, self.config, sinks=[])
        log.record('c12', 'COMMAND_FRAME', 'TX', {}, raw=b'command')
        event = log.items.popleft()[0]
        log.persist([event])
        log.record('sitl', 'TELEMETRY', 'RX', {'padding': 'x' * 1000}, group=('gps',))
        telemetry = log.sampler.collect(log.items, 10000, True)
        log.items.clear()
        log.persist(telemetry)
        rows = self.records()
        self.assertTrue(any(row['kind'] == 'COMMAND_FRAME' for row in rows))
        self.assertFalse(any(row['kind'] == 'TELEMETRY' for row in rows))
        report = next(row for row in rows if row['kind'] == 'LOG_DROPPED')['data']
        self.assertEqual((report['first_seq'], report['last_seq'], report['count']), (2, 2, 1))
        self.assertEqual(report['session_id'], log.session)
        log.record('sitl', 'DIAGNOSTIC', 'RX', {}, raw=b'bad', group=('bad',))
        diagnostic = log.sampler.collect(log.items, 20000, True)[0]
        self.assertNotIn('raw_b64', diagnostic)
        self.assertEqual(diagnostic['data']['raw_samples_omitted'], 1)
        self.assertEqual(log.spool_bytes, sum(path.stat().st_size for path in self.directory.glob('*.json')))

    def test_pending_status_is_uploaded_before_old_data_and_reports_range(self):
        with patch('pcb_log.threading.Thread'):
            log = PcbLog('SIM1', self.directory, self.config, sinks=[])
        log.record('c12', 'COMMAND_FRAME', 'TX', {}, raw=b'command')
        log.persist([log.items.popleft()[0]])
        status = log.status_record(100)
        self.assertEqual(status['data']['pending_batches'], 1)
        self.assertIsNotNone(status['data']['first_time'])
        log.persist([status])
        self.assertEqual(json.loads(log.next_batch().read_bytes())['records'][0]['kind'], 'LOG_STATUS')

    def test_disk_failure_retries_uncommitted_rows_without_losing_action(self):
        with patch('pcb_log.threading.Thread'):
            log = PcbLog('SIM1', self.directory, self.config, sinks=[])
        log.record('c12', 'COMMAND_FRAME', 'TX', {}, raw=b'command')
        original = log.persist
        attempts = []
        def persist(rows):
            attempts.append(len(rows))
            if len(attempts) == 1:
                raise OSError('temporary disk failure')
            original(rows)
        log.persist = persist
        log.stopping = True
        with self.assertLogs('pcb.pcb_log', level='ERROR'):
            log.write_loop()
        self.assertEqual(attempts, [1, 1])
        self.assertEqual(self.records()[0]['seq'], 1)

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

    def test_group_limits_apply_before_upload_and_allow_first_batch(self):
        self.config.update(batch_size=1, group_max_batches=2, group_max_bytes=196608)
        log = PcbLog('SIM1', self.directory, self.config, sinks=[])
        for point in range(4):
            log.record('mission', 'ARRIVED', 'LOCAL', {'point': point})
        log.close()
        sizes = []

        def send(group):
            sizes.append(len(group))
            return [dict(batch_id=batch['batch_id'], session_id=batch['session_id'],
                         device_id='SIM1', accepted_count=1) for batch in group]

        log.uploader.upload = send
        self.assertTrue(log.upload_once())
        self.config['group_max_bytes'] = 1
        self.assertTrue(log.upload_once())
        self.assertEqual(sizes, [2, 1])
        self.assertEqual(len(log.batches), 1)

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
        log.uploader.credential = 'test'
        log.uploader.http = MagicMock()
        response = log.uploader.http.open.return_value.__enter__.return_value
        response.read.return_value = b'{}'
        with self.assertRaisesRegex(RuntimeError, '确认不匹配'):
            log.upload_once()
        self.assertEqual(path.read_bytes(), original)
        response.read.return_value = json.dumps(dict(batch_id=batch['batch_id'], device_id='SIM1',
                                                     session_id=initial.session, accepted_count=1)).encode()
        self.assertTrue(log.upload_once())
        self.assertFalse(path.exists())
        self.assertNotEqual(log.session, initial.session)

    def test_full_queue_evicts_aggregatable_item_and_preserves_raw_packets(self):
        self.config['queue_limit'] = 2
        with patch('pcb_log.threading.Thread'):
            log = PcbLog('SIM1', self.directory, self.config)
        log.record('sitl', 'TELEMETRY', 'RX', {}, group=('position',))
        log.record('c12', 'FRAME', 'RX', {}, raw=b'first')
        log.record('c12', 'COMMAND_FRAME', 'TX', {}, raw=b'second')
        self.assertEqual([row['direction'] for row, _ in log.items], ['RX', 'TX'])
        self.assertEqual(log.dropped, 1)
        self.assertTrue(all('raw_b64' in row for row, _ in log.items))

    def test_observer_failure_does_not_lose_archive(self):
        sink = MagicMock()
        sink.write.side_effect = RuntimeError('observer unavailable')
        with self.assertLogs('pcb.pcb_log', level='ERROR'):
            log = PcbLog('SIM1', self.directory, self.config, sinks=[sink])
            log.record('c12', 'FRAME', 'RX', {}, raw=b'packet')
            log.close()
        rows = [row for path in self.directory.glob('*.json')
                for row in json.loads(path.read_bytes())['records']]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['raw_b64'], 'cGFja2V0')

    def test_rejection_preserves_original_batch_and_records_discard(self):
        log = PcbLog('SIM1', self.directory, self.config)
        log.record('c12', 'FRAME', 'RX', {}, raw=b'reply', execution_id='run')
        log.close()
        path = next(self.directory.glob('*.json'))
        original = path.read_bytes()
        self.config.update(upload_url='http://127.0.0.1/logs', auth_device_id='device', upload_timeout_s=1)
        log.uploader.http = MagicMock()
        log.uploader.http.open.side_effect = HTTPError('http://127.0.0.1/logs', 422, 'invalid', {}, None)
        with self.assertLogs('pcb.log_upload', level='ERROR'):
            self.assertTrue(log.upload_once())
        self.assertEqual(path.with_suffix('.rejected').read_bytes(), original)
        rows = [row for file in self.directory.glob('*.json') for row in json.loads(file.read_bytes())['records']]
        self.assertEqual(rows[0]['data']['reason'], 'upload_rejected')

    def test_observer_preserves_sequence_session_direction_and_raw_data(self):
        log = PcbLog('SIM1', self.directory, self.config)
        log.record('c12', 'COMMAND_FRAME', 'TX', {}, execution_id='run', action_id='action', raw=b'command')
        log.record('c12', 'FRAME', 'RX', {}, execution_id='run', action_id='action', raw=b'reply')
        log.close()
        batch = json.loads(next(self.directory.glob('*.json')).read_bytes())
        observed = [json.loads(line) for line in (self.directory / 'observer.ndjson').read_text().splitlines()]
        self.assertEqual(observed, batch['records'])
        self.assertEqual(batch['session_id'], log.session)
        self.assertEqual([row['seq'] for row in observed], [1, 2])
        self.assertEqual([row['direction'] for row in observed], ['TX', 'RX'])
        self.assertTrue(all(row['action_id'] == 'action' and row.get('raw_b64') for row in observed))
