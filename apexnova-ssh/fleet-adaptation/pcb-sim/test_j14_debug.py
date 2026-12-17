import base64
import json
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pcb_board.j14_debug import J14DebugCapture, RotatingCapture


class DebugCaptureTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / 'config.json'
        self.logs = self.root / 'logs'

    def switch(self, value):
        staged = self.config.with_suffix('.tmp')
        staged.write_text(json.dumps({'debug_mode': value}))
        staged.replace(self.config)

    def wait_for(self, predicate):
        until = time.monotonic() + 3
        while not predicate():
            self.assertLess(time.monotonic(), until, 'debug writer did not reach expected state')
            time.sleep(0.01)

    def records(self):
        return [json.loads(line) for path in sorted(self.logs.glob('*.jsonl'))
                for line in path.read_text().splitlines() if line.endswith('}')]

    def capture(self, **kwargs):
        capture = J14DebugCapture(self.config, self.logs, poll_s=0.02, **kwargs)
        self.addCleanup(capture.close)
        return capture

    def test_live_switch_retains_files_and_original_bytes(self):
        capture = self.capture()
        writer = capture.thread
        capture.event('disabled')
        self.assertFalse(self.logs.exists())
        self.switch(True)
        self.wait_for(lambda: capture.enabled)
        self.switch('invalid')
        time.sleep(0.06)
        self.assertTrue(capture.enabled)
        raw = b'\xfd\x10\x00\xff'  # A partial frame as seen before protocol parsing.
        capture.wire('RX', raw, 17)
        capture.wire('TX', b'\x01\xff', 19, request_seq=5)
        capture.event('reply_timeout', request_seq=5)
        self.wait_for(lambda: len(self.records()) == 3)
        self.switch(False)
        self.wait_for(lambda: not capture.enabled)
        capture.event('disabled')
        capture.close()
        self.assertIs(capture.thread, writer)
        rx, tx, timeout = self.records()
        self.assertEqual((rx['direction'], rx['monotonic_ns'], base64.b64decode(rx['raw_b64'])),
                         ('RX', 17, raw))
        self.assertEqual((tx['direction'], tx['request_seq']), ('TX', 5))
        self.assertEqual(timeout['event'], 'reply_timeout')

    def test_quota_includes_current_file_and_existing_files_after_restart(self):
        for run in range(2):
            capture = RotatingCapture(self.logs, 320, 150)
            for index in range(12):
                capture.append({'id': run * 12 + index, 'data': 'x' * 48})
                self.assertLessEqual(sum(path.stat().st_size for path in self.logs.iterdir()), 320)
        ids = [record['id'] for record in self.records()]
        self.assertEqual(ids, list(range(ids[0], 24)))
        self.assertGreaterEqual(ids[0], 12)

    def test_busy_writer_drops_and_counts_without_waiting_for_disk(self):
        entered = threading.Event()
        release = threading.Event()
        append = RotatingCapture.append

        def stalled(writer, event):
            entered.set()
            if not release.wait(3):
                raise OSError('test writer stalled')
            append(writer, event)

        with patch.object(RotatingCapture, 'append', stalled):
            self.switch(True)
            capture = self.capture(queue_size=1)
            self.wait_for(lambda: capture.enabled)
            capture.event('first')
            self.assertTrue(entered.wait(3))
            try:
                capture.event('second')
                capture.event('third')
                self.assertEqual(capture.dropped, 1)
            finally:
                release.set()
            self.wait_for(lambda: len(self.records()) == 3)
        self.assertEqual(next(record['count'] for record in self.records()
                              if record['event'] == 'dropped'), 1)
