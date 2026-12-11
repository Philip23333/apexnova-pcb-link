"""Bounded original-photo download from the fixed C12 FTP endpoint."""
import asyncio
import re
import time

CAMERA_HOST = '192.168.144.108'
CAMERA_PORT = 2121
PHOTO_DIRECTORY = '/photo'
MAX_IMAGE_BYTES = 16 * 1024 * 1024
VISIBLE_PHOTO = re.compile(r'vis_[0-9]{17}\.jpg')


async def bounded(awaitable, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        if hasattr(awaitable, 'close'):
            awaitable.close()
        raise asyncio.TimeoutError()
    return await asyncio.wait_for(awaitable, remaining)


async def reply(reader, deadline):
    code = None
    lines, total = [], 0
    for _ in range(32):
        raw = await bounded(reader.readline(), deadline)
        total += len(raw)
        if not raw.endswith(b'\r\n') or total > 8192:
            raise ValueError('invalid_ftp_reply')
        text = raw[:-2].decode('ascii')
        lines.append(text)
        match = re.match(r'([1-5][0-9]{2})([ -])', text)
        if code is None:
            if match is None:
                raise ValueError('invalid_ftp_reply')
            code = int(match[1])
            if match[2] == ' ':
                return code, text
        elif text.startswith(str(code) + ' '):
            return code, '\n'.join(lines)
    raise ValueError('ftp_reply_limit')


async def command(writer, reader, text, deadline, expected):
    writer.write(text.encode('ascii') + b'\r\n')
    await bounded(writer.drain(), deadline)
    code, response = await reply(reader, deadline)
    if code not in expected:
        raise ValueError('unexpected_ftp_reply')
    return code, response


async def download(filename, size, timeout):
    if not VISIBLE_PHOTO.fullmatch(filename) or not 0 < size <= MAX_IMAGE_BYTES:
        raise ValueError('C12 成片标识无效')
    deadline = time.monotonic() + timeout
    writers = []
    try:
        reader, writer = await bounded(
            asyncio.open_connection(CAMERA_HOST, CAMERA_PORT), deadline)
        writers.append(writer)
        if (await reply(reader, deadline))[0] != 220:
            raise RuntimeError('C12 文件服务握手失败')
        code, _ = await command(writer, reader, 'USER anonymous', deadline, (230, 331))
        if code == 331:
            await command(writer, reader, 'PASS ', deadline, (230,))
        await command(writer, reader, 'TYPE I', deadline, (200,))
        _, response = await command(writer, reader, 'PASV', deadline, (227,))
        passive = re.search(r'\(([0-9]+(?:,[0-9]+){5})\)', response)
        if not passive:
            raise RuntimeError('C12 FTP PASV 响应无效')
        values = [int(value) for value in passive[1].split(',')]
        if any(value > 255 for value in values) or not (port := values[4] * 256 + values[5]):
            raise RuntimeError('C12 FTP 数据端口无效')
        data_reader, data_writer = await bounded(
            asyncio.open_connection(CAMERA_HOST, port), deadline)
        writers.append(data_writer)
        await command(writer, reader, 'RETR ' + PHOTO_DIRECTORY + '/' + filename,
                             deadline, (125, 150))
        data = await bounded(data_reader.readexactly(size), deadline)
        extra = await bounded(data_reader.read(1), deadline)
        if extra or (await reply(reader, deadline))[0] != 226:
            raise RuntimeError('C12 原图字节数或 FTP 完成状态不匹配')
        return data
    finally:
        for writer in reversed(writers):
            writer.close()

