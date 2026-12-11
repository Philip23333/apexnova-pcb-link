"""Exercise the independent FTP client with real local control/data streams."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from pcb_board import c12_ftp


class OriginalPhotoTransferTest(IsolatedAsyncioTestCase):
    async def transfer(self, content=b"jpeg", size=4, completion=226, stall=False):
        commands = []
        connections = set()
        tasks = set()
        release = asyncio.Event()

        async def data(reader, writer):
            connections.add(writer)
            if stall:
                await release.wait()
            else:
                writer.write(content)
                await writer.drain()
            writer.close()

        data_server = await asyncio.start_server(data, '127.0.0.1', 0)
        data_port = data_server.sockets[0].getsockname()[1]

        async def control(reader, writer):
            task = asyncio.current_task()
            tasks.add(task)
            connections.add(writer)
            try:
                writer.write(b'220 Welcome\r\n')
                await writer.drain()
                while line := await reader.readline():
                    command = line.decode().strip()
                    commands.append(command)
                    if command.startswith('USER'):
                        response = '331 Password'
                    elif command.startswith('PASS'):
                        response = '230 Logged in'
                    elif command == 'TYPE I':
                        response = '200 Binary'
                    elif command == 'PASV':
                        response = f'227 Passive (1,2,3,4,{data_port // 256},{data_port % 256})'
                    else:
                        response = f'150 Data\r\n{completion} Complete'
                    writer.write(response.encode() + b'\r\n')
                    await writer.drain()
            finally:
                tasks.discard(task)
                writer.close()

        control_server = await asyncio.start_server(control, '127.0.0.1', 0)
        control_port = control_server.sockets[0].getsockname()[1]
        open_connection = asyncio.open_connection
        destinations = []

        async def connect(host, port):
            destinations.append((host, port))
            return await open_connection('127.0.0.1', control_port if port == c12_ftp.CAMERA_PORT else port)

        try:
            with patch.object(c12_ftp.asyncio, 'open_connection', side_effect=connect):
                result = await c12_ftp.download('vis_20210101143013743.jpg', size, .05 if stall else 1)
            self.assertEqual([host for host, _ in destinations], [c12_ftp.CAMERA_HOST] * 2)
            self.assertEqual(commands, ['USER anonymous', 'PASS', 'TYPE I', 'PASV',
                                        'RETR /photo/vis_20210101143013743.jpg'])
            return result
        finally:
            release.set()
            for writer in connections:
                writer.close()
            for server in (data_server, control_server):
                server.close()
                await server.wait_closed()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_exact_file_and_completion(self):
        self.assertEqual(await self.transfer(), b'jpeg')

    async def test_short_or_extra_file_is_rejected(self):
        for content in (b'abc', b'abcde'):
            with self.subTest(content=content), self.assertRaises((EOFError, RuntimeError)):
                await self.transfer(content)

    async def test_failed_completion_is_rejected(self):
        with self.assertRaises(RuntimeError):
            await self.transfer(completion=451)

    async def test_total_deadline_closes_stalled_data_connection(self):
        with self.assertRaises(TimeoutError):
            await self.transfer(stall=True)
