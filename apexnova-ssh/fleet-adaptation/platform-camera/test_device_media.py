"""Focused media-agent checks; no Gazebo or flight commands are issued."""
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from uuid import uuid4

spec = importlib.util.spec_from_file_location('device_media', Path(__file__).with_name('device-media.py'))
media = importlib.util.module_from_spec(spec)
spec.loader.exec_module(media)


class FakeCamera:
    error = ''
    def __init__(self, *args):
        self.closed = False
    def photo(self, path):
        path.write_bytes(b'jpeg-simulator')
        return media.utc()
    def apply_gimbal(self, config):
        self.gimbal = config
        return dict(pitchDeg=config['pitchDeg'], yawDeg=config['yawDeg'])
    def close(self):
        self.closed = True


class MediaTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        probe = patch.object(media, 'probe', return_value=({}, dict(width=640, height=480)))
        probe.start()
        self.addCleanup(probe.stop)
        self.device, self.run = 'SIM00000000000000001', str(uuid4())
        self.agent = media.Agent(dict(record_dir=self.temp.name, vehicles=[dict(device_id=self.device, ui_port=9461)]), FakeCamera)
        self.points = [dict(action='TAKE_PHOTO', mode='TIME', interval=1), dict(action='NONE', mode='STOP', interval=0)]
        self.reports = []
        self.agent.adapter = self.adapter
        self.body = dict(waypointCount=2)
        self.session = self.agent.start(self.device, self.run, self.body)

    def adapter(self, device, endpoint, cursor=None, payload=None):
        if endpoint == 'state':
            return {'state': {'payload': {'armed': False}}}
        if endpoint == 'camera-mission':
            return self.points
        if endpoint == 'camera-capture':
            self.reports.append(payload)
        return []

    def event(self, name, payload, at=None):
        return dict(direction='uplink', name=name, time=at or int(time.time()*1000), payload=dict(payload=payload))

    def arrival(self, seq, at=None, position=None):
        return dict(direction='camera', name='WAYPOINT_REACHED', time=at or int(time.time()*1000),
                    payload=dict(seq=seq, position=position))

    def test_start_is_idempotent_and_bound_to_configuration(self):
        self.assertIs(self.session, self.agent.start(self.device, self.run, self.body))
        with self.assertRaises(ValueError):
            self.agent.start(self.device, self.run, dict(waypoints=[dict(action='NONE', mode='STOP', interval=0)]*2))
        with self.assertRaises(ValueError):
            self.agent.start(self.device, str(uuid4()), self.body)

    def test_restart_preserves_media_and_marks_the_real_recording_gap(self):
        self.session.photo(0, 'single')
        (self.session.directory/'segment_000000.mp4').write_bytes(b'previous-segment')
        self.session.save()
        indices = []
        def camera(*args):
            indices.append(args[-1])
            return FakeCamera()
        recovered = media.Agent(self.agent.config, camera).get(self.device, self.run)
        self.assertEqual([2], indices)
        self.assertEqual('RECORDING', recovered.state['status'])
        self.assertEqual(1, len(recovered.state['files']))
        self.assertTrue(recovered.state['warnings'])

    def test_restart_and_idempotent_prepare_keep_frozen_output_configuration(self):
        original = self.session.state['mediaConfig']
        updated = media.normalize_camera(self.agent.config['camera'])
        updated['photo'].update(width=320, height=240, jpeg_quality=5)
        updated['recording'].update(width=320, height=240, fps=5, crf=28)
        self.agent.config['camera'] = updated
        self.assertEqual(original, self.agent.start(self.device, self.run, self.body).state['mediaConfig'])
        configs = []
        def camera(vehicle, config, *args):
            configs.append(config['camera'])
            return FakeCamera()
        recovered = media.Agent(self.agent.config, camera).get(self.device, self.run)
        self.assertEqual([original], configs)
        self.assertEqual(original, recovered.state['mediaConfig'])
        self.assertNotEqual(updated, original)

    def test_source_change_stops_old_run_and_preserves_photo(self):
        self.session.photo(0, 'single')
        self.session.save()
        updated = media.normalize_camera(dict(width=1280, height=720, fps=15))
        recovered = media.Agent({**self.agent.config, 'camera': updated}, FakeCamera).get(self.device, self.run)
        self.assertEqual('STOPPED', recovered.state['status'])
        self.assertIn('采集源配置已变化', recovered.state['error'])
        self.assertEqual(640, recovered.state['files'][0]['width'])
        self.assertTrue((recovered.directory / 'waypoint-1.jpg').is_file())

    def test_local_arrival_and_automatic_photos_pause_without_observation(self):
        s = self.session
        at = int(time.time()*1000)
        s.event(self.event('HEARTBEAT', dict(base_mode=128, custom_mode=15), at))
        arrival = self.arrival(0, at)
        s.event(arrival); s.event(arrival)
        s.event(self.event('GLOBAL_POSITION_INT', dict(lat=220000000, lon=1080000000, relative_alt=6000), at))
        s.event(self.event('GLOBAL_POSITION_INT', dict(lat=220000000, lon=1080000000, relative_alt=6000), at+1100))
        self.assertEqual(['single', 'auto-1'], [f['trigger'] for f in s.state['files']])
        s.event(self.event('HEARTBEAT', dict(base_mode=128, custom_mode=11), at+1200))
        s.event(self.event('GLOBAL_POSITION_INT', dict(lat=220000000, lon=1080000000), at+6000))
        self.assertEqual(2, len(s.state['files']))
        self.assertEqual('RECORDING', s.state['status'])

    def test_connection_loss_does_not_stop_and_finish_waits_for_landing(self):
        self.agent.adapter = lambda *_: (_ for _ in ()).throw(ConnectionError('offline'))
        with self.assertRaises(ConnectionError): self.session.poll()
        self.session.finish()
        self.assertEqual('RECORDING', self.session.state['status'])
        self.assertFalse(self.session.camera.closed)
        self.session.event(self.event('EXTENDED_SYS_STATE', dict(landed_state=1)))
        self.session.event(self.event('HEARTBEAT', dict(base_mode=0, custom_mode=12)))
        self.session.finish()
        self.assertEqual('STOPPED', self.session.state['status'])
        self.assertIn('error', self.session.state['files'][0])

    def test_gimbal_applies_on_arrival_before_photo_and_keeps_waypoint_identity(self):
        s = self.session
        config = dict(action='ANGLE', pitchDeg=-60, yawDeg=30)
        s.state['waypoints'][0]['gimbal'] = config
        s.event(self.event('MISSION_CURRENT', dict(seq=0)))
        self.assertFalse(hasattr(s.camera, 'gimbal'))
        self.assertEqual([], s.state['files'])
        s.event(self.event('MISSION_CURRENT', dict(seq=0)))
        s.event(self.arrival(0))
        self.assertEqual(1, len(s.state['gimbalActions']))
        self.assertEqual(0, s.state['files'][0]['sequence'])
        self.assertEqual(config, s.state['files'][0]['gimbal'])

    def test_failed_gimbal_never_saves_photo_with_the_previous_angle(self):
        s = self.session
        s.state['waypoints'][0]['gimbal'] = dict(action='ANGLE', pitchDeg=-60, yawDeg=30)
        s.camera.apply_gimbal = lambda *_: (_ for _ in ()).throw(ValueError('云台超时'))
        s.event(self.arrival(0))
        self.assertEqual('云台超时', s.state['files'][0]['error'])
        self.assertFalse((s.directory / 'waypoint-1.jpg').exists())

    def test_twenty_metre_leg_has_b_and_c_single_photos_and_two_metre_photos(self):
        s = self.session
        config = dict(action='ANGLE', pitchDeg=45, yawDeg=50)
        s.state['waypoints'] = [dict(action='TAKE_PHOTO', mode='DISTANCE_XY', interval=2, gimbal=config),
                                dict(action='TAKE_PHOTO', mode='STOP', interval=0, gimbal=config)]
        at = int(time.time()*1000)
        def position(metres):
            return dict(lat=round(metres/111195*1e7), lon=0, relative_alt=10000, hdg=0)
        s.event(self.event('HEARTBEAT', dict(base_mode=128, custom_mode=15), at))
        s.event(self.arrival(0, at, position(0)))
        for m in range(1, 20):
            s.event(self.event('GLOBAL_POSITION_INT', position(m), at+m*200))
        s.event(self.arrival(1, at+4000, position(20)))
        s.event(self.event('GLOBAL_POSITION_INT', position(22), at+4400))
        files = s.state['files']
        self.assertEqual(['single', *[f'auto-{i}' for i in range(1,10)], 'single'], [f['trigger'] for f in files])
        self.assertEqual([0]*10+[1], [f['sequence'] for f in files])
        self.assertTrue(all(f['gimbal'] == config for f in files))
        self.assertEqual(list(range(11)), [r['image_index'] for r in self.reports])
        self.assertTrue(all(r['capture_result'] == 1 and r['q'] != [0]*4 for r in self.reports))

    def test_files_only_after_stop_support_range_and_verified_ack(self):
        s = self.session
        s.photo(0, 'single')
        server = media.ThreadingHTTPServer(('127.0.0.1', 0), media.handler(self.agent, 'test-token'))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}/v1/devices/{self.device}/runs/{self.run}'
        headers = dict(Authorization='Bearer test-token', Range='bytes=2-5')
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError) as pending: urlopen(Request(base+'/files/waypoint-1.jpg', headers=headers))
        self.assertEqual(404, pending.exception.code)
        pending.exception.close()
        s.state['status'] = 'STOPPED'
        with urlopen(Request(base+'/files/waypoint-1.jpg', headers=headers)) as response:
            self.assertEqual(206, response.status)
            self.assertEqual(b'eg-s', response.read())
        receipt = dict(filename='waypoint-1.jpg', sha256=s.state['files'][0]['sha256'])
        with urlopen(Request(base+'/ack', data=json.dumps(dict(files=[receipt])).encode(), headers=headers)) as response:
            self.assertIsNotNone(json.load(response)['files'][0]['acknowledgedAt'])


if __name__ == '__main__':
    unittest.main()
