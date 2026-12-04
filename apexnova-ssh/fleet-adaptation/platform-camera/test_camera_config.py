"""Only split configuration and the real media encoders; no flight or network."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from camera_config import normalize_camera, raw_input_args, recording_args, stream_args


class CameraConfigTest(unittest.TestCase):
    def test_legacy_dimensions_are_preserved_and_defaults_are_independent(self):
        config = normalize_camera(dict(width=640, height=480, fps=15))
        for name in ('source', 'photo', 'recording', 'stream'):
            self.assertEqual((640, 480), (config[name]['width'], config[name]['height']))
        config['photo']['width'] = 320
        self.assertEqual(640, config['source']['width'])
        self.assertEqual(640, normalize_camera()['photo']['width'])

    def test_invalid_dimensions_rates_and_quality_are_rejected(self):
        for name, key, value in [('source', 'width', 641), ('source', 'fps', True),
                ('photo', 'width', 1280), ('photo', 'jpeg_quality', 0),
                ('recording', 'fps', 30), ('recording', 'crf', 52),
                ('stream', 'bitrate_kbps', 0), ('stream', 'height', 481)]:
            with self.subTest(name=name, key=key, value=value):
                with self.assertRaises(ValueError):
                    normalize_camera({name: {key: value}})
        with self.assertRaises(ValueError):
            normalize_camera(dict(width=640, photo={}))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires ffmpeg/ffprobe')
    def test_photo_recording_and_stream_have_independent_actual_outputs(self):
        spec = importlib.util.spec_from_file_location('device_media', Path(__file__).with_name('device-media.py'))
        media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(media)
        config = normalize_camera(dict(
            source=dict(width=320, height=240, fps=15),
            photo=dict(width=320, height=240, jpeg_quality=4),
            recording=dict(width=256, height=144, fps=7, crf=25),
            stream=dict(width=160, height=120, fps=5, bitrate_kbps=256)))
        frame = bytes((20, 140, 230)) * (320*240)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            camera = object.__new__(media.Camera)
            camera.camera, camera.latest, camera.last_at = config, frame, time.time()
            camera.photo(path / 'photo.jpg')
            _, dimensions = media.probe(path / 'photo.jpg')
            self.assertEqual(dict(width=320, height=240), dimensions)
            for name, args, expected_rate in [('recording', recording_args(config), '7/1'),
                                               ('stream', stream_args(config), '5/1')]:
                with self.subTest(output=name):
                    video = path / (name + '.mp4')
                    subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
                        *raw_input_args(config['source']), *args, str(video)],
                        input=frame*30, capture_output=True, check=True, timeout=15)
                    info, dimensions = media.probe(video)
                    self.assertEqual({k: config[name][k] for k in ('width', 'height')}, dimensions)
                    self.assertEqual(expected_rate, info['streams'][0]['avg_frame_rate'])
                    self.assertAlmostEqual(2, float(info['format']['duration']), delta=.2)


if __name__ == '__main__':
    unittest.main()
