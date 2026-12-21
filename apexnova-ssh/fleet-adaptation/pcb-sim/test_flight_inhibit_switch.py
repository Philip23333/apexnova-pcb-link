"""Temporary failure-inhibit switch retains task exclusivity."""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from server import Registry, Conflict

class FlightInhibitSwitchTest(unittest.TestCase):
    def registry(self, root):
        settings = SimpleNamespace(vehicle={}, data=Path(root), max_waypoints=10,
                                   arrival=None, flight={'mode': 'simulation'})
        return Registry(settings, None, None, None)

    def test_default_still_creates_lock(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, {}, clear=True):
            registry = self.registry(root)
            registry.inhibit_flight('old-run')
            self.assertTrue(registry.flight_inhibit.exists())
            self.assertTrue(registry.refresh_flight_inhibit())

    def test_disabled_neither_creates_nor_enforces_old_lock(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, {'PCB_FLIGHT_INHIBIT_ENABLED': 'false'}):
            registry = self.registry(root)
            registry.inhibit_flight('new-run')
            self.assertFalse(registry.flight_inhibit.exists())
            registry.flight_inhibit.write_text('{}')
            self.assertFalse(registry.refresh_flight_inhibit())
            self.assertEqual(registry.flight_status(), (False, False))
            registry.active = 'active-run'
            with self.assertRaisesRegex(Conflict, '正在执行'):
                registry.start({'run_id': 'next-run'})

if __name__ == '__main__':
    unittest.main()
