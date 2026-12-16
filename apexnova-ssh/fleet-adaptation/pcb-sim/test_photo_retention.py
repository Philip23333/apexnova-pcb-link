from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
from pcb import photo_retention as retention


class RetentionTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rid, cid = str(uuid4()), str(uuid4())
        self.run = dict(pack=dict(device_id='PCB', run_id=rid), status='FAILED', photos=[
            dict(capture_id=cid, size_bytes=3, sha256=sha256(b'abc').hexdigest())])
        self.registry = SimpleNamespace(active=None, lock=RLock(), root=Path(tmp.name), runs={rid: self.run})
        self.image = Path(tmp.name) / rid / (cid + '.jpg')
        self.image.parent.mkdir()
        self.image.write_bytes(b'abc')
        self.args = (self.registry, 'PCB', rid, cid, 3, sha256(b'abc').hexdigest())

    def sweep(self, age):
        with patch('time.time', return_value=10000 + age):
            retention.sweep(self.registry, 'PCB')

    def test_custom_retention_and_warning(self):
        policy = dict(retention.DEFAULT_POLICY, keep_days=2, low_space_pct=20)
        with patch('time.time', return_value=10000):
            retention.confirm(*self.args)
        with patch('shutil.disk_usage', return_value=SimpleNamespace(total=100, free=15)), \
                patch('time.time', return_value=10000 + 2 * 86400), \
                self.assertLogs('pcb.photo_retention', level='WARNING'):
            retention.sweep(self.registry, 'PCB', policy)
        self.assertFalse(self.image.exists())

    def test_confirmed_only_after_seven_days(self):
        self.sweep(9999999)
        self.assertTrue(self.image.exists())
        with patch('time.time', return_value=10000):
            retention.confirm(*self.args)
        retention.confirm(*self.args)
        self.sweep(7 * 86400 - 1)
        self.assertTrue(self.image.exists())
        self.sweep(7 * 86400)
        self.assertFalse(self.image.exists())

    def test_reject_bad_receipt_and_changed_image(self):
        with self.assertRaises(ValueError):
            retention.confirm(*self.args[:-1], 'wrong')
        retention.confirm(*self.args)
        self.image.write_bytes(b'xyz')
        self.sweep(3000000000)
        self.assertTrue(self.image.exists())

    def test_active_and_symlink_protected(self):
        retention.confirm(*self.args)
        self.registry.active = self.args[2]
        self.sweep(3000000000)
        self.registry.active = None
        target = self.image.with_suffix('.original')
        self.image.rename(target)
        self.image.symlink_to(target)
        self.sweep(3000000000)
        self.assertTrue(self.image.is_symlink())
        self.assertTrue(target.exists())

    @patch('shutil.disk_usage', return_value=SimpleNamespace(free=9, total=100))
    def test_low_space_alert_without_deletion(self, _):
        with self.assertLogs('pcb.photo_retention', level='WARNING'):
            retention.sweep(self.registry, 'PCB')
        self.assertTrue(self.image.exists())
