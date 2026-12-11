"""Contracts shared by the scheduler and the C12 task agent."""
import asyncio
import importlib.util
import json
import sys
import time
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from c12 import C12Camera
from server import Registry


def board_module():
    class HardwareDriver:
        @property
        def pose_feedback(self):
            return self.pose_tick, ()

        @property
        def action_pending(self):
            return self.busy or any(task and not task.done() for task in (self.motion_task, self.photo_task))

        async def wait_photo_completion(self):
            if self.photo_task:
                await asyncio.shield(self.photo_task)

        def __init__(self):
            self.pose_tick = time.monotonic()
            self.busy = False
            self.motion_task = self.photo_task = None

    class ControlError(RuntimeError):
        pass

    package = types.ModuleType('webcontrol')
    package.agent = types.SimpleNamespace()
    package.photo = types.SimpleNamespace()
    package.protocol = types.SimpleNamespace(ControlError=ControlError)
    control = types.ModuleType('webcontrol.control')
    control.HardwareDriver = HardwareDriver
    path = Path(__file__).parent / 'pcb_board' / 'c12_board_agent.py'
    spec = importlib.util.spec_from_file_location('pcb_board.contract_board_agent', path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'webcontrol': package, 'webcontrol.control': control}):
        spec.loader.exec_module(module)
    return module


class TaskSocketContracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.board = board_module()
        self.driver = self.board.MissionDriver({
            'socket': 'unused', 'pitch_template': '#TPUG6wGAP{angle}10', 'pose_max_age_s': 30,
        })
        self.driver.read_confirmed = AsyncMock(return_value=({'filename': 'vis_test.jpg', 'size_bytes': 8}, b'jpeg\nraw'))
        self.server = await asyncio.start_server(self.driver.handle_task, '127.0.0.1', 0, limit=8192)
        self.port = self.server.sockets[0].getsockname()[1]
        self.connections = []

    async def asyncTearDown(self):
        for _, writer in self.connections:
            writer.close()
            await writer.wait_closed()
        for _ in range(100):
            if not self.driver.connections:
                break
            await asyncio.sleep(.001)
        self.server.close()
        await self.server.wait_closed()

    async def connect(self):
        connection = await asyncio.open_connection('127.0.0.1', self.port)
        self.connections.append(connection)
        return connection

    async def exchange(self, connection, **request):
        reader, writer = connection
        writer.write(json.dumps(request).encode() + b'\n')
        await writer.drain()
        return json.loads(await asyncio.wait_for(reader.readline(), 1))

    async def test_negotiation_is_slot_free_and_rejects_unknown_version(self):
        owner = await self.connect()
        await self.exchange(owner, op='acquire')
        probe = await self.connect()
        self.assertEqual(await self.exchange(probe, op='negotiate', versions=[1]), {'result': {'version': 1}})
        self.assertIn('error', await self.exchange(probe, op='negotiate', versions=[2]))
        self.assertIn('error', await self.exchange(probe, op='capture', version=2, capture_id=str(uuid4())))
        self.assertEqual(self.driver.captures, {})
        self.assertIsNotNone(self.driver.owner)

    async def test_wire_request_boundary_matches_original_reader(self):
        connection = await self.connect()
        for size in (8192, 8193):
            prefix, suffix = b'{"op":"check","padding":"', b'"}\n'
            line = prefix + b'x' * (size - len(prefix) - len(suffix)) + suffix
            connection[1].write(line)
            await connection[1].drain()
            self.assertEqual(json.loads(await connection[0].readline()), {'result': {'ready': True}})
        connection[1].write(b'x' * 8193 + b'\n')
        await connection[1].drain()
        self.assertEqual(await asyncio.wait_for(connection[0].readline(), 1), b'')

    async def test_legacy_request_and_exclusive_owner(self):
        owner = await self.connect()
        other = await self.connect()
        self.assertEqual(await self.exchange(owner, op='acquire', run_id=str(uuid4())), {'result': {'ready': True}})
        self.assertIn('error', await self.exchange(other, op='acquire'))
        self.assertIsNotNone(self.driver.owner)

    async def test_photo_read_has_no_slot_and_preserves_following_json(self):
        connection = await self.connect()
        reply = await self.exchange(connection, op='read_photo', capture_id=str(uuid4()))
        self.assertEqual(await connection[0].readexactly(reply['result']['size_bytes']), b'jpeg\nraw')
        self.assertEqual(await self.exchange(connection, op='check'), {'result': {'ready': True}})
        self.assertIsNone(self.driver.owner)

    async def test_photo_read_while_another_connection_owns_slot(self):
        owner = await self.connect()
        await self.exchange(owner, op='acquire')
        reader = await self.connect()
        self.assertIn('result', await self.exchange(reader, op='read_photo', capture_id=str(uuid4())))
        self.assertEqual(await reader[0].readexactly(8), b'jpeg\nraw')

    async def test_disconnect_cancels_pose_waits_photo_and_releases_slot(self):
        owner = await self.connect()
        await self.exchange(owner, op='acquire')
        pose = self.driver.pose_task = asyncio.create_task(asyncio.sleep(10))
        photo = self.driver.photo_task = asyncio.create_task(asyncio.sleep(.01))
        self.driver.captures['old'] = {}
        owner[1].close()
        await owner[1].wait_closed()
        for _ in range(100):
            if self.driver.owner is None:
                break
            await asyncio.sleep(.002)
        self.assertIsNone(self.driver.owner)
        self.assertTrue(pose.cancelled())
        self.assertTrue(photo.done())
        self.assertEqual(self.driver.captures, {})
        self.assertIn('result', await self.exchange(await self.connect(), op='acquire'))


class StorageContracts(unittest.TestCase):
    def test_negotiation_accepts_new_and_legacy_agents_without_retrying_action(self):
        from io import BytesIO
        from pcb.c12_task_protocol import negotiate
        class Duplex(BytesIO):
            def write(self, data):
                return len(data)
        for response, expected in ((b'{"result":{"version":1}}\n', 1),
                                   ('{"error":"请先获取 C12 动作槽"}\n'.encode(), None),
                                   ('{"error":"未知 C12 操作"}\n'.encode(), None)):
            self.assertEqual(negotiate(Duplex(response)), expected)
        with self.assertRaises(RuntimeError):
            negotiate(Duplex(b'{"result":{"version":2}}\n'))

    def test_request_boundary_preserves_streamreader_limit(self):
        from pcb.c12_task_protocol import REQUEST_LINE_BYTES, decode_request
        request = b'{"op":"check","padding":"' + b'x' * (REQUEST_LINE_BYTES - 28) + b'"}\n'
        self.assertEqual(len(request), REQUEST_LINE_BYTES)
        self.assertEqual(decode_request(request)['op'], 'check')
        with self.assertRaises(ValueError):
            decode_request(request[:-2] + b'xx"}\n')

    def test_json_response_leaves_binary_bytes_buffered(self):
        from io import BytesIO
        class Duplex(BytesIO):
            def write(self, data):
                return len(data)
        stream = Duplex(b'{"result":{"size_bytes":8}}\n' + b'jpeg\nraw')
        self.assertEqual(C12Camera.call(stream, 'read_photo'), {'size_bytes': 8})
        self.assertEqual(stream.read(), b'jpeg\nraw')

    def test_recovery_fetches_pending_media_without_opening_camera_or_shutter(self):
        with TemporaryDirectory() as directory:
            registry = Registry.__new__(Registry)
            registry.root = Path(directory)
            registry.active = 'run'
            import threading
            registry.lock = threading.RLock()
            photo = dict(type='MEDIA_PENDING', id=1, at='time', capture_id=str(uuid4()), filename='image.jpg', size_bytes=8)
            registry.runs = {'run': dict(events=[photo], photos=[])}
            registry.event = Mock()
            registry.cameras = Mock()
            registry.cameras.recover.return_value = {'capture_id': photo['capture_id']}
            registry.recover(['run'])
            registry.cameras.recover.assert_called_once()
            self.assertEqual([call.args[1] for call in registry.event.call_args_list], ['PHOTO', 'FAILED'])
            self.assertIsNone(registry.active)
