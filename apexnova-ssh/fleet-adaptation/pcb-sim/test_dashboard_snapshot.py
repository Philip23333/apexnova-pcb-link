import json
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from pcb.dashboard_snapshot import DashboardSnapshot


class DashboardSnapshotTest(TestCase):
    def test_snapshot_is_bounded_and_excludes_event_payloads(self):
        with tempfile.TemporaryDirectory() as root:
            runs = {str(n): dict(status='ACCEPTED', events=[dict(id=i, at=f'2026-12-19T00:{n:02}:{i:02}Z', type='ARRIVED', token='secret') for i in range(30)]) for n in range(12)}
            registry = SimpleNamespace(root=Path(root), lock=threading.RLock(), active='11', runs=runs, journal=True)
            sampler = DashboardSnapshot(registry)
            sampler.acknowledged()
            snapshot = sampler.snapshot({'connected': True, 'heartbeat_age_s': 0.2})
            self.assertEqual(snapshot['task']['id'], '11')
            self.assertEqual(len(snapshot['events']), 20)
            self.assertNotIn('secret', json.dumps(snapshot))
            self.assertLess(len(json.dumps(snapshot).encode()), 16000)
            self.assertIsNotNone(snapshot['connections'][0]['last_ack_at_ms'])
            self.assertGreater(snapshot['resources']['disk_total_bytes'], 0)

    def test_missing_proc_metrics_are_unavailable(self):
        with tempfile.TemporaryDirectory() as root:
            sampler = DashboardSnapshot(SimpleNamespace(root=Path(root)))
            with patch('pcb.dashboard_snapshot.Path.read_text', side_effect=OSError):
                resources = sampler.resources()
            self.assertIsNone(resources['cpu_pct'])
            self.assertIsNone(resources['memory_total_bytes'])
            self.assertGreater(resources['disk_total_bytes'], 0)
