import hashlib
import tempfile
import unittest
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from pcb.config_model import read_options
from pcb.media_storage import MediaStorage, SpaceLimit, configuration
from pcb.photo_retention import confirm, sweep
from pcb.recording import Recording


class MediaStorageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.options = read_options(Path(__file__).parent / 'conf/examples/c12/task-media-storage.json')
        self.options.update(directory='media', total_quota_gb=2e-8, photo_quota_gb=1e-8,
                            video_quota_gb=1e-8, min_filesystem_free_gib=.001)
        self.store = MediaStorage(configuration(self.options), self.root)
        self.run = str(uuid4())
        for kind in ('photo', 'video'):
            self.store.directory(kind, self.run).mkdir()

    def test_service_loads_the_unified_profile(self):
        import json
        from pcb.configuration import load_service
        profile = self.root / 'config.json'
        expected = read_options(Path(__file__).parent / 'conf/examples/c12/task-recording-source.json')
        self.options['recording'].update(expected)  # Legacy unified profile embedded the source.
        profile.write_text(json.dumps(dict(flight=dict(mode='real'), media_storage=self.options)))
        args = SimpleNamespace(config=profile, device=None, data=None, token_file=None,
                               host=None, port=None, runtime=None, sitl_port=None)
        settings = load_service(args)
        self.assertEqual(settings.media_storage['keep_days'], 7)
        self.assertEqual(settings.recording['rtsp_url'], expected['rtsp_url'])

    def test_independent_write_limits_count_temporary_video(self):
        (self.store.directory('video', self.run) / 'partial.mp4').write_bytes(bytes(8))
        self.store.check_write('photo', 10)
        with self.assertRaises(SpaceLimit):
            self.store.check_write('video', 3)
        self.assertIn('video 80.0%', self.store.warning)
        with patch('pcb.media_storage.shutil.disk_usage', return_value=SimpleNamespace(free=0)):
            with self.assertRaises(SpaceLimit):
                self.store.check_write('photo')

    def test_archived_video_expires_and_unconfirmed_video_stays(self):
        capture, pending = str(uuid4()), str(uuid4())
        video, other = (self.store.directory('video', self.run) / (x + '.mp4') for x in (capture, pending))
        for path in (video, other):
            path.write_bytes(b'abc')
        digest = hashlib.sha256(b'abc').hexdigest()
        run = dict(pack=dict(device_id='C12', run_id=self.run), status='SUCCEEDED',
                   videos=[dict(capture_id=x, size_bytes=3, sha256=digest) for x in (capture, pending)])
        registry = SimpleNamespace(root=self.root, active=None, lock=RLock(), media_storage=self.store,
                                   runs={self.run: run})
        policy = dict(keep_days=7, low_space_pct=0)
        with patch('time.time', return_value=1000):
            confirm(registry, 'C12', self.run, capture, 3, digest, kind='video')
        with patch('time.time', return_value=999 + 7 * 86400):
            sweep(registry, 'C12', policy, kind='video')
        self.assertTrue(video.exists())
        with patch('time.time', return_value=1000 + 7 * 86400):
            sweep(registry, 'C12', policy, kind='video')
        self.assertFalse(video.exists())
        self.assertTrue(other.exists())

    def test_full_video_quota_skips_recording_without_start_failure(self):
        directory = self.store.directory('video', self.run)
        (directory / 'full.mp4').write_bytes(bytes(10))
        events = []
        recorder = Recording(self.options['recording'], directory, self.run,
                             lambda kind, **_: events.append(kind), storage=self.store)
        with patch('pcb.recording.available', return_value=True), patch('pcb.recording.subprocess.Popen') as process:
            recorder.start()
            recorder.stop()
            process.assert_not_called()
        self.assertEqual(events, ['RECORDING_GAP'])
