"""API owns the failure lock; PCB keeps only active-run concurrency."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from server import Registry, Conflict
from mission import Mission, StopRequested

class ExecutionLockTest(unittest.TestCase):
    def registry(self, root):
        settings = SimpleNamespace(vehicle={}, data=Path(root), max_waypoints=10,
                                   arrival=None, flight={'mode': 'simulation'})
        return Registry(settings, None, None, None)

    def test_old_file_is_ignored_and_active_run_still_blocks(self):
        with TemporaryDirectory() as root:
            old = Path(root) / 'flight-inhibit.json'
            old.write_text('{}')
            registry = self.registry(root)
            self.assertEqual(registry.flight_status(), (False, False))
            self.assertEqual(old.read_text(), '{}')
            registry.active = 'active-run'
            with self.assertRaisesRegex(Conflict, '正在执行'):
                registry.start({'run_id': 'next-run'})

    def test_failed_event_does_not_create_persistent_lock(self):
        with TemporaryDirectory() as root:
            registry = self.registry(root)
            (Path(root) / 'run').mkdir()
            registry.runs['run'] = dict(status='TAKEOFF', events=[], photos=[])
            registry.event('run', 'FAILED', reason='test', stop_confirmed=True)
            self.assertTrue(registry.runs['run']['stop_confirmed'])
            self.assertFalse((Path(root) / 'flight-inhibit.json').exists())

    def test_stop_is_idempotent_and_not_a_confirmation(self):
        with TemporaryDirectory() as root:
            registry = self.registry(root)
            registry.runs['run'] = dict(status='TAKEOFF')
            registry.active = 'run'
            for _ in range(2):
                self.assertEqual(registry.stop('run')['status'], 'TAKEOFF')
            self.assertEqual(registry.stop_requests, {'run'})
            self.assertNotIn('stop_confirmed', registry.runs['run'])
            with self.assertRaises(ValueError): registry.stop('missing')

    def test_mission_stop_does_not_interrupt_failure_cleanup(self):
        mission = Mission.__new__(Mission)
        mission.cancelled = lambda: True
        mission.handling_failure = False
        with self.assertRaises(StopRequested): mission.check_stop()
        mission.handling_failure = True
        mission.check_stop()

if __name__ == '__main__':
    unittest.main()
