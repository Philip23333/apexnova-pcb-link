import importlib
import json
import os
import sys
import time
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pcb.config_model import defaults
from pcb.j14_logging import J14Log
from pcb.pcb_log import PcbLog


@unittest.skipUnless(os.environ.get('PCB_J14_SOURCE'), 'PCB_J14_SOURCE points to the installed J14 source snapshot')
class J14ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, 'path', [os.environ['PCB_J14_SOURCE'], *sys.path]))
        self.frames = importlib.import_module('pcb_board.j14_frames')

    def packet(self, message_id, payload, extra, sequence=0):
        body = bytes([len(payload), 0, 0, sequence, 1, 1]) + message_id.to_bytes(3, 'little') + payload
        return b'\xfd' + body + self.frames.mav_crc(body + bytes([extra])).to_bytes(2, 'little')

    def test_all_defined_messages_decode_and_preserve_full_original_frames(self):
        for key, definition in self.frames.MESSAGES.items():
            with self.subTest(message_id=key):
                packet = self.packet(int(key), bytes(definition['length']), definition['crc_extra'])
                result = list(self.frames.records(bytearray(packet), byte_starts=[123] * len(packet)))
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]['msg'], definition['name'])
                self.assertEqual(bytes.fromhex(result[0]['raw_hex']), packet)
                self.assertEqual(result[0]['check_status'], 'VALID')
                self.assertEqual(result[0]['rx_monotonic_ns'], 123)

    def test_unknown_53031_crc_and_framing_are_diagnostics_and_preserve_samples(self):
        unknown = bytes.fromhex('fd1a00009d010127cf00ef584c00ae5dd43f0000803fae5dd43f000000000000000001013a59')
        row = list(self.frames.records(bytearray(unknown)))[0]
        self.assertEqual((row['message_id'], row['reason'], row['check_status']), (53031, 'PENDING_DECODE', 'VALID'))
        definition = self.frames.MESSAGES['0']
        valid = self.packet(0, bytes(definition['length']), definition['crc_extra'])
        bad = valid[:-2] + b'\x00\x00'
        counts = Counter()
        rows = list(self.frames.records(bytearray(b'garbage' + bad + valid), statistics=counts))
        self.assertEqual(counts['crc_rejects'], 1)
        self.assertTrue(any(item.get('reason') == 'FRAMING_ERROR' for item in rows))
        self.assertEqual(next(item for item in rows if item.get('reason') == 'CRC_ERROR')['raw_hex'], bad.hex())
        self.assertEqual(rows[-1]['msg'], 'HEARTBEAT')
        outer = self.packet(900000, valid, 1)
        unknown = list(self.frames.records(bytearray(outer)))[0]
        self.assertEqual(unknown['msg'], 'DIAGNOSTIC')
        self.assertEqual(unknown['message_id'], 900000)
        self.assertEqual(unknown['check_status'], 'UNKNOWN')

    def test_live_entry_groups_three_gps_instances_and_keeps_state_transitions(self):
        with TemporaryDirectory() as directory:
            journal = PcbLog('SIM1', directory, dict(defaults()['logging'], window_ms=10000), sinks=[])
            logger = J14Log(journal, 3)
            definition = self.frames.MESSAGES['232']
            field = next(field for field in definition['fields'] if field['name'] == 'gps_id')
            for instance in range(3):
                payload = bytearray(definition['length'])
                payload[field['offset']] = instance
                packet = self.packet(232, payload, definition['crc_extra'])
                for _ in range(2):
                    row = list(self.frames.records(bytearray(packet)))[0]
                    row['rx_monotonic_ns'] = time.monotonic_ns()
                    logger.record(row)
            logger.heartbeat_at = time.monotonic()
            logger.link()
            logger.heartbeat_at -= 5
            logger.link()
            journal.close()
            rows = [row for path in Path(directory).glob('*.json') for row in json.loads(path.read_bytes())['records']]
            gps = [row for row in rows if row['kind'] == 'TELEMETRY']
            self.assertEqual(sorted((row['data']['instance'], row['data']['count']) for row in gps), [(0, 2), (1, 2), (2, 2)])
            self.assertTrue(all(row.get('raw_b64') for row in gps))
            self.assertEqual([row['kind'] for row in rows if row['kind'].startswith('HEARTBEAT_')],
                             ['HEARTBEAT_RESTORED', 'HEARTBEAT_TIMEOUT'])
