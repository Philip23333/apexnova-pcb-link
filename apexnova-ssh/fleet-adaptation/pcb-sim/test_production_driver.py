"""Run against a hash-verified local copy of the patched production package."""
import asyncio
import hashlib
import importlib
import json
import os
import sys
import time
from types import ModuleType
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch
from pcb.pcb_log import PcbLog
from pcb.config_model import defaults


@skipUnless(os.environ.get('PCB_DRIVER_SOURCE'), 'PCB_DRIVER_SOURCE points to the verified webcontrol parent')
class ProductionDriverContractTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        source = Path(os.environ['PCB_DRIVER_SOURCE']) / 'webcontrol'
        manifest = json.loads((Path(__file__).parent / 'production-patches/manifest.json').read_text())
        for name, hashes in manifest.items():
            self.assertEqual(hashlib.sha256((source / name).read_bytes()).hexdigest(), hashes['sha256_after'])
        self.enterContext(patch.dict(sys.modules))
        self.enterContext(patch.object(sys, 'path', [os.environ['PCB_DRIVER_SOURCE'], *sys.path]))
        if 'aiohttp' not in sys.modules:
            # WSS is replaced below. HardwareDriver, protocol and FTP logic are real.
            aiohttp = ModuleType('aiohttp')
            aiohttp.ClientError = type('ClientError', (Exception,), {})
            self.enterContext(patch.dict(sys.modules, {'aiohttp': aiohttp}))
        self.control = importlib.import_module('webcontrol.control')
        self.agent = importlib.import_module('webcontrol.agent')
        path = Path(__file__).parent / 'pcb_board/c12_board_agent.py'
        spec = importlib.util.spec_from_file_location('pcb_board.production_contract_agent', path)
        self.board = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.board)

    async def test_c12_periodic_pose_aggregates_with_raw_and_retains_reply_and_action(self):
        with TemporaryDirectory() as directory:
            log = PcbLog('SIM1', directory, dict(defaults()['logging'], window_ms=10000), sinks=[])
            driver = self.board.MissionDriver(dict(socket='unused'))
            driver.journal = log
            endpoint = self.control.CAMERA_ENDPOINT
            def packet(body):
                return body + f'{sum(body) & 255:02X}'.encode()
            first = packet(b'#tpUGCrGAC000100020003')
            last = packet(b'#tpUGCrGAC000400050006')
            self.assertIsNotNone(self.control.parse_pose(first))
            driver.datagram_received(first, endpoint)
            reference = driver.pose_evidence('first-action')
            log.record('c12', 'ACTION', 'LOCAL', {}, related_records=reference, action_id='first-action')
            driver.datagram_received(last, endpoint)
            driver.datagram_received(last, endpoint)
            invalid = last[:-2] + b'00'
            driver.datagram_received(invalid, endpoint)
            driver.datagram_received(invalid, endpoint)
            driver.after_frame_send(self.control.protocol.CAPTURE, {'id': 'capture'})
            log.close()
            records = [row for path in Path(directory).glob('*.json') for row in json.loads(path.read_bytes())['records']]
            sample = next(row for row in records if row['kind'] == 'TELEMETRY')
            self.assertEqual(sample['data']['count'], 3)
            import base64
            self.assertEqual(base64.b64decode(sample['raw_b64']), last)
            self.assertFalse(any(row['kind'] == 'FRAME' for row in records))
            self.assertEqual(next(row for row in records if row['kind'] == 'DIAGNOSTIC')['data']['count'], 2)
            self.assertTrue(any(row['kind'] == 'SHUTTER_FRAME' and row['action_id'] == 'capture' for row in records))

    async def test_explicit_factory_and_cleanup(self):
        driver = Mock(start=AsyncMock(), close=AsyncMock())
        factory = Mock(return_value=driver)
        session = Mock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        async def stop(*args, **kwargs):
            raise asyncio.CancelledError()
        with patch.object(self.agent.aiohttp, 'ClientSession', return_value=session, create=True), patch.object(
                self.agent.aiohttp, 'ClientTimeout', create=True), patch.object(
                self.agent, 'agent_connection', side_effect=stop):
            with self.assertRaises(asyncio.CancelledError):
                await self.agent.run_agent('wss://example.test/api/agent/ws', 'x' * 32, 'pcb-test',
                                           hardware=True, driver_factory=factory)
        factory.assert_called_once_with()
        driver.start.assert_awaited_once()
        driver.close.assert_awaited_once()

    async def test_frame_hook_order_and_rejection(self):
        driver = self.control.HardwareDriver()
        calls = []
        driver.transport = Mock()
        driver.transport.is_closing.return_value = False
        driver.transport.sendto.side_effect = lambda packet: calls.append('send')
        driver.before_frame_send = lambda *args: calls.append('before')
        driver.after_frame_send = lambda *args: calls.append('after')
        envelope = dict(expires_tick=time.monotonic() + 1)
        driver.send_frame(b'frame', envelope)
        self.assertEqual(calls, ['before', 'send', 'after'])
        driver.before_frame_send = Mock(side_effect=RuntimeError('unstable'))
        with self.assertRaises(RuntimeError):
            driver.send_frame(b'frame', envelope)
        self.assertEqual(calls, ['before', 'send', 'after'])

    async def test_capture_uses_production_baseline_and_one_shutter(self):
        driver = self.control.HardwareDriver()
        driver.transport = Mock()
        driver.transport.is_closing.return_value = False
        driver.after_frame_send = Mock()
        with patch.object(self.control.photo, 'list_photos', new=AsyncMock(return_value={})), patch.object(
                driver, '_observe_photo', new=AsyncMock()):
            result = await driver.capture_once(dict(id='capture', expires_tick=time.monotonic() + 2))
            await driver.wait_photo_completion()
        self.assertTrue(result['capture_sent'])
        driver.transport.sendto.assert_called_once_with(self.control.protocol.CAPTURE)
        self.assertEqual(driver.photo_result()['command_id'], 'capture')

    async def test_mission_driver_blocks_manual_control_and_uses_extension_contract(self):
        driver = self.board.MissionDriver(dict(socket='unused', pitch_template='#TPUG6wGAP{angle}10',
                                                pose_max_age_s=1))
        driver.pose_tick = time.monotonic()
        driver.ready()
        driver.owner = object()
        with self.assertRaises(self.control.protocol.ControlError):
            await driver.execute({})
        driver.owner = None
        driver.busy = True
        with self.assertRaises(RuntimeError):
            driver.ready()

    async def test_photo_failure_does_not_leave_owner_locked(self):
        driver = self.board.MissionDriver(dict(socket='unused'))
        reader = asyncio.StreamReader()
        reader.feed_eof()
        writer = Mock()
        driver.owner = writer
        driver.wait_photo_completion = AsyncMock(side_effect=RuntimeError('photo failure'))
        with self.assertRaises(RuntimeError):
            await driver.handle_task(reader, writer)
        self.assertIsNone(driver.owner)
        self.assertEqual(driver.captures, {})

    def shutter_driver(self):
        cfg = json.loads((Path(__file__).parent / 'c12-agent.example.json').read_text())
        cfg.pop('logging')
        driver = self.board.MissionDriver(cfg)
        driver.transport = Mock()
        driver.transport.is_closing.return_value = False
        driver.pose_task = Mock()
        driver.pose_task.result.return_value = time.monotonic() - 2
        driver.active_pose = ('action', {'yaw': 0, 'pitch': -45})
        driver.journal = Mock()
        driver._observe_photo = AsyncMock()
        self.baseline = self.enterContext(patch.object(self.control.photo, 'list_photos', new=AsyncMock(return_value={})))
        self.samples(driver)
        return driver

    def samples(self, driver, drift=.8):
        driver.pose_tick = time.monotonic()
        driver.pose_samples.clear()
        driver.pose_samples.extend((driver.pose_tick - i * .05, (2.5, -45, drift * (i % 2)))
                                   for i in reversed(range(6)))

    async def test_shutter_pose_lost_during_baseline_then_recovered(self):
        driver = self.shutter_driver()
        def baseline(deadline):
            if self.baseline.await_count == 1:
                self.samples(driver, 1.1)
            return {}
        self.baseline.side_effect = baseline
        with patch.object(self.board.asyncio, 'sleep', new=AsyncMock(side_effect=lambda _: self.samples(driver))):
            sent = await driver.capture('id')
        await driver.wait_photo_completion()
        self.assertEqual(await driver.capture('id'), sent)
        self.assertEqual(self.baseline.await_count, 2)
        driver.transport.sendto.assert_called_once_with(self.control.protocol.CAPTURE)
        failure = driver.journal.record.call_args_list[0].args[3]
        self.assertEqual((failure['stage'], failure['axis'], failure['drift_deg']), ('before_send', 'roll', 1.1))

    async def test_shutter_persistent_failure_stops_after_three_rechecks(self):
        driver = self.shutter_driver()
        driver.pose_tick -= 1
        with patch.object(self.board.asyncio, 'sleep', new=AsyncMock()) as delay:
            with self.assertRaises(self.board.PoseUnstable):
                await driver.capture('id')
            self.assertEqual(delay.await_count, 3)
        self.assertEqual(driver.journal.record.call_args.args[3]['reason'], 'stale')
        self.baseline.assert_not_awaited()
        driver.transport.sendto.assert_not_called()

    async def test_shutter_uncertain_write_never_retried(self):
        driver = self.shutter_driver()
        driver.transport.sendto.side_effect = OSError('transport')
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                await driver.capture('id')
        driver.transport.sendto.assert_called_once()

    async def test_shutter_disconnect_during_baseline(self):
        driver = self.shutter_driver()
        reader = asyncio.StreamReader()
        self.baseline.side_effect = lambda _: reader.feed_eof()
        with self.assertRaises(self.control.protocol.ControlError) as error:
            await driver.capture('id', reader)
        self.assertEqual(error.exception.code, 'task_closed')
        driver.transport.sendto.assert_not_called()

    async def test_shutter_recheck_preserves_shorter_request_deadline(self):
        driver = self.shutter_driver()
        driver.config['capture_request_s'] = .2
        driver.pose_tick -= 1
        with patch.object(self.board.asyncio, 'sleep', new=AsyncMock()) as delay:
            with self.assertRaises(self.board.PoseUnstable):
                await driver.capture('id')
            delay.assert_not_awaited()
        driver.transport.sendto.assert_not_called()
