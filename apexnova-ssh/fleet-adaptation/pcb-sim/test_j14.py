"""Exercise real J14 socket reads and the authenticated telemetry entry point."""
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from pcb.config_model import effective_config, validate_config
from pcb.j14 import J14Telemetry, MAX_STATUS_BYTES
from pcb.server import handler


class J14TelemetryTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = dict(enabled=True, socket=self.root / 'j14.sock',
                           request_timeout_s=.5, max_age_s=3)
        self.tick = time.monotonic_ns()
        self.status = dict(ok=True, service='j14-gpio', rx_mode='sampling',
                           rx_frames={'HEARTBEAT': 10}, crc_rejects=0, tx_complete=0, latest={
            'HEARTBEAT': dict(sys=1, comp=1, rx_monotonic_ns=self.tick, base_mode=1, system_status=3, custom_mode=3),
            'ATTITUDE': dict(sys=1, comp=1, rx_monotonic_ns=self.tick, roll_deg=-.7, pitch_deg=.8, yaw_deg=-70),
            'SYS_STATUS': dict(sys=1, comp=1, rx_monotonic_ns=self.tick, voltage_battery_raw=4830, battery_pct=None),
        })

    def read(self, response=None):
        response = json.dumps(self.status).encode() if response is None else response
        requests = []
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(str(self.config['socket']))
            listener.listen(1)

            def serve():
                with listener.accept()[0] as client:
                    requests.append(client.recv(100))
                    client.sendall(response)

            worker = threading.Thread(target=serve)
            worker.start()
            result = J14Telemetry(self.config).snapshot()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(requests, [b'status'])
        return result

    def test_live_snapshot_preserves_records_and_vendor_units(self):
        result = self.read()
        self.assertTrue(result['connected'])
        self.assertEqual(result['values']['voltage_v'], 48.3)
        self.assertIsNone(result['values']['battery_pct'])
        self.assertFalse(result['values']['armed'])
        self.assertEqual(result['messages']['ATTITUDE']['data'], self.status['latest']['ATTITUDE'])

    def test_stale_message_values_are_cleared_individually(self):
        self.status['latest']['ATTITUDE']['rx_monotonic_ns'] -= 5_000_000_000
        result = self.read()
        self.assertTrue(result['connected'])
        self.assertIsNone(result['values']['roll_deg'])
        self.assertFalse(result['messages']['ATTITUDE']['fresh'])

    def test_gps_snapshot_keeps_instances_separate_from_last_frame(self):
        self.config['gps_input_ids'] = [1, 2]
        records = {
            str(gps_id): dict(msg='GPS_INPUT', gps_id=gps_id, fix_type=fix, sys=1, comp=1,
                              rx_monotonic_ns=self.tick, check_status='VALID')
            for gps_id, fix in [(0, 0), (1, 3), (2, 3)]
        }
        self.status['latest']['GPS_INPUT'] = records['0']
        self.status['gps_inputs'] = records
        result = self.read()
        self.assertEqual(result['gps_input_ids'], (1, 2))
        self.assertEqual(result['messages']['GPS_INPUT']['data']['fix_type'], 0)
        for gps_id in (1, 2):
            self.assertEqual(result['gps_inputs'][gps_id]['data'], records[str(gps_id)])

    def test_old_or_wrong_source_heartbeat_cannot_show_connected(self):
        self.status['latest']['HEARTBEAT']['sys'] = 2
        self.assertFalse(self.read()['connected'])
        self.config['socket'] = self.root / 'second.sock'
        self.status['latest']['HEARTBEAT'].update(sys=1, rx_monotonic_ns=self.tick - 5_000_000_000)
        result = self.read()
        self.assertEqual(result['state'], 'stale')
        self.assertIsNone(result['values']['armed'])

    def test_missing_service_and_disabled_collection_are_explicit(self):
        self.assertEqual(J14Telemetry(self.config).snapshot()['state'], 'unavailable')
        self.config['enabled'] = False
        self.assertEqual(J14Telemetry(self.config).snapshot()['state'], 'disabled')

    def test_invalid_and_truncated_responses_are_rejected(self):
        self.assertEqual(self.read(b'[]')['state'], 'unavailable')
        self.config['socket'] = self.root / 'second.sock'
        self.assertEqual(self.read(b'x' * (MAX_STATUS_BYTES + 1))['state'], 'unavailable')

    def test_config_rejects_invalid_enabled_and_timeout(self):
        for changes in ({'enabled': 'true'}, {'enabled': True, 'request_timeout_s': 0},
                        {'socket': ''}, {'enabled': True, 'max_age_s': 0}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_config(effective_config({'flight': {'j14': changes}}))

    def test_http_endpoint_authenticates_and_reads_existing_service(self):
        telemetry = J14Telemetry(self.config)
        registry = SimpleNamespace(telemetry=telemetry)
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(registry, b'x' * 32))
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}/telemetry'
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(url)
        self.assertEqual(error.exception.code, 401)
        error.exception.close()
        request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + 'x' * 32})
        with patch.object(telemetry, 'snapshot', return_value={'state': 'connected'}) as snapshot:
            with urllib.request.urlopen(request) as response:
                self.assertEqual(json.load(response), {'state': 'connected'})
            snapshot.assert_called_once()
