"""Board-side task commands using the production C12 hardware driver."""
import asyncio
import json
import os
import re
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from webcontrol import agent, photo, protocol
from webcontrol.control import HardwareDriver

from pcb_log import PcbLog


def angle_packet(template, angle):
    frame = template.replace('{angle}', f'{round(angle * 100) & 0xffff:04X}').encode('ascii')
    return frame + f'{sum(frame) & 255:02X}'.encode('ascii')


async def download(filename, size, timeout):
    if not photo.VISIBLE_PHOTO.fullmatch(filename) or not 0 < size <= photo.MAX_IMAGE_BYTES:
        raise ValueError('C12 成片标识无效')
    deadline = time.monotonic() + timeout
    writers = []
    try:
        reader, writer = await photo._bounded(
            asyncio.open_connection(photo.CAMERA_HOST, photo.CAMERA_PORT), deadline)
        writers.append(writer)
        if (await photo._reply(reader, deadline))[0] != 220:
            raise RuntimeError('C12 文件服务握手失败')
        code, _ = await photo._command(writer, reader, 'USER anonymous', deadline, (230, 331))
        if code == 331:
            await photo._command(writer, reader, 'PASS ', deadline, (230,))
        await photo._command(writer, reader, 'TYPE I', deadline, (200,))
        _, response = await photo._command(writer, reader, 'PASV', deadline, (227,))
        passive = re.search(r'\(([0-9]+(?:,[0-9]+){5})\)', response)
        if not passive:
            raise RuntimeError('C12 FTP PASV 响应无效')
        values = [int(value) for value in passive[1].split(',')]
        if any(value > 255 for value in values) or not (port := values[4] * 256 + values[5]):
            raise RuntimeError('C12 FTP 数据端口无效')
        data_reader, data_writer = await photo._bounded(
            asyncio.open_connection(photo.CAMERA_HOST, port), deadline)
        writers.append(data_writer)
        await photo._command(writer, reader, 'RETR ' + photo.PHOTO_DIRECTORY + '/' + filename,
                             deadline, (125, 150))
        data = await photo._bounded(data_reader.readexactly(size), deadline)
        extra = await photo._bounded(data_reader.read(1), deadline)
        if extra or (await photo._reply(reader, deadline))[0] != 226:
            raise RuntimeError('C12 原图字节数或 FTP 完成状态不匹配')
        return data
    finally:
        for writer in reversed(writers):
            writer.close()


class MissionDriver(HardwareDriver):
    def __init__(self, config):
        super().__init__()
        self.config = config
        self.socket_path = Path(config['socket'])
        self.receipts = Path(config.get('media_receipts', '/home/neardi/c12-platform/state/pcb-photo-receipts'))
        self.server = self.owner = self.pose_task = None
        self.active_pose = None
        self.run_id = None
        self.last_pose_frame = None
        self.stable_action = None
        log_config = config.get('logging')
        self.journal = PcbLog(log_config['device_id'], log_config['spool'], log_config) if log_config else None
        self.captures = {}
        self.connections = set()
        self.templates = {'yaw': '#TPUG6wGAY{angle}10', 'pitch': config.get('pitch_template')}
        if self.templates['pitch'] and not re.fullmatch(
                r'#[A-Za-z0-9]{9}\{angle\}[A-F0-9]{2}', self.templates['pitch']):
            raise ValueError('板载 pitch_template 格式无效')

    async def start(self):
        self.receipts.mkdir(mode=0o700, parents=True, exist_ok=True)
        await super().start()
        if stat.S_IMODE(self.socket_path.parent.stat().st_mode) & 0o022:
            raise ValueError('C12 Socket 目录须由服务用户控制')
        self.server = await asyncio.start_unix_server(self.handle_task, path=self.socket_path, limit=8192)
        self.socket_path.chmod(0o660)

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            for connection in tuple(self.connections):
                connection.close()
            self.socket_path.unlink(missing_ok=True)
        try:
            await super().close()
        finally:
            if self.journal:
                self.journal.close()

    def datagram_received(self, packet, address):
        prior = self.pose_tick
        super().datagram_received(packet, address)
        if self.pose_tick == prior:
            return
        self.last_pose_frame = packet
        if self.journal:
            values = dict(zip(('yaw', 'pitch', 'roll'), self.pose_samples[-1][1]))
            self.journal.record('c12', 'TELEMETRY', 'RX', dict(values, message_type='GAC'),
                                execution_id=self.run_id, raw=packet, group=('c12', 'GAC'))

    async def execute(self, envelope):
        if self.owner:
            raise protocol.ControlError('device_busy', 'PCB 任务正在使用 C12 动作槽', 409)
        return await super().execute(envelope)

    def ready(self):
        if not self.templates['pitch']:
            raise RuntimeError('板载配置缺少已验证的 C12 绝对俯仰报文')
        if not self.pose_tick or time.monotonic() - self.pose_tick > self.config['pose_max_age_s']:
            raise RuntimeError('板端未收到新鲜 C12 姿态')
        if self.owner or self.busy or any(task and not task.done() for task in (self.motion_task, self.photo_task)):
            raise RuntimeError('C12 动作槽被占用')

    def stable(self, after, targets):
        now = time.monotonic()
        age = self.config['pose_max_age_s']
        window = self.config['pose_window_s']
        if not self.pose_tick or now - self.pose_tick > age:
            return False
        samples = [(tick, values) for tick, values in self.pose_samples if tick > after and now - tick <= window]
        if len(samples) < self.config['pose_min_samples'] or samples[-1][0] - samples[0][0] < self.config['pose_span_s']:
            return False
        for axis, values in zip(('yaw', 'pitch', 'roll'), zip(*(sample[1] for sample in samples))):
            if max(values) - min(values) > self.config['pose_drift_deg']:
                return False
            if axis in targets and max(abs(value - targets[axis]) for value in values) > self.config['pose_error_deg']:
                return False
        return True

    async def move(self, targets):
        for axis, value in targets.items():
            sent = time.monotonic()
            deadline = sent + self.config['axis_timeout_s']
            self._send(angle_packet(self.templates[axis], value),
                       {'expires_tick': deadline, 'id': self.active_pose[0],
                        'mission_angle': {'axis': axis, 'target_deg': value}})
            while not self.stable(sent, {axis: value}):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f'C12 {axis} 未在时限内到位')
                await asyncio.sleep(.04)
        return sent

    def pose(self, action_id, target):
        action_id = str(UUID(action_id))
        if set(target) != {'yaw', 'pitch'}:
            raise ValueError('需指定 C12 偏航和俯仰角')
        targets = {axis: target[axis] for axis in ('yaw', 'pitch')}
        for axis, value in targets.items():
            minimum, maximum = self.config[axis + '_limits_deg']
            if type(value) not in (int, float) or not minimum <= value <= maximum:
                raise ValueError(f'C12 {axis} 超出设备行程')
        identity = (action_id, targets)
        if not self.pose_task or self.active_pose != identity:
            if self.pose_task and not self.pose_task.done():
                raise RuntimeError('上一个 C12 设角动作仍在执行')
            self.active_pose = identity
            self.pose_task = asyncio.create_task(self.move(targets))
        if not self.pose_task.done() or not self.stable(self.pose_task.result(), targets):
            return {'stable': False}
        values = dict(zip(('yaw', 'pitch', 'roll'), self.pose_samples[-1][1]))
        if self.journal and self.stable_action != action_id:
            self.journal.record('c12', 'POSE_STABLE_FRAME', 'RX', dict(values, target=targets),
                                execution_id=self.run_id, action_id=action_id, raw=self.last_pose_frame)
            self.stable_action = action_id
        return {'stable': True, 'feedback': True, **values}

    def _send(self, packet, envelope):
        if packet == protocol.CAPTURE and 'mission_pose' in envelope:
            after, targets = envelope['mission_pose']
            if not self.stable(after, targets):
                raise protocol.ControlError('pose_unstable', '快门前 C12 姿态已失稳', 409)
        super()._send(packet, envelope)
        if self.journal:
            kind = 'SHUTTER_FRAME' if packet == protocol.CAPTURE else 'COMMAND_FRAME'
            self.journal.record('c12', kind, 'TX', envelope.get('mission_angle', {}),
                                execution_id=self.run_id, action_id=envelope.get('id'), raw=packet)

    async def capture(self, capture_id):
        if capture_id in self.captures:
            if 'sent' not in self.captures[capture_id]:
                raise RuntimeError('C12 快门发送结果待核对')
            return self.captures[capture_id]['sent']
        if not self.pose_task or not self.pose_task.done():
            raise RuntimeError('C12 尚未到位')
        after, targets = self.pose_task.result(), self.active_pose[1]
        if not self.stable(after, targets):
            raise RuntimeError('C12 快门前姿态失稳')
        record = self.captures[capture_id] = {}
        reply = await self._capture({
            'id': capture_id, 'expires_tick': time.monotonic() + self.config['capture_request_s'],
            'mission_pose': (after, targets),
        })
        if not reply.get('capture_sent'):
            raise RuntimeError('C12 快门发送结果待核对')
        record['sent'] = {'command_id': capture_id, 'captured_at': datetime.now(timezone.utc).isoformat()}
        return record['sent']

    async def result(self, capture_id):
        record = self.captures[capture_id]
        if 'file' not in record:
            if self.photo['command_id'] != capture_id:
                raise RuntimeError('C12 成片命令不匹配')
            if self.photo_task:
                await asyncio.shield(self.photo_task)
            if self.photo['state'] != 'confirmed':
                raise RuntimeError('C12 TF 卡成片未确认')
            file = {'filename': self.photo['basename'], 'size_bytes': self.photo['bytes']}
            receipt = self.receipts / (capture_id + '.json')
            temporary = receipt.with_suffix('.tmp')
            temporary.write_text(json.dumps(file), encoding='utf-8')
            temporary.replace(receipt)
            record['file'] = file
        return record['file']

    async def read_confirmed(self, capture_id):
        receipt = self.receipts / (capture_id + '.json')
        if not receipt.is_file():
            raise RuntimeError('C12 成片凭据不存在')
        result = json.loads(receipt.read_text(encoding='utf-8'))
        raw = await download(result['filename'], result['size_bytes'], self.config['download_timeout_s'])
        return result, raw

    async def handle_task(self, reader, writer):
        self.connections.add(writer)
        try:
            while line := await reader.readline():
                raw = None
                try:
                    request = json.loads(line)
                    op = request['op']
                    if op in ('check', 'acquire'):
                        self.ready()
                        if op == 'acquire':
                            self.run_id = str(UUID(request['run_id'])) if 'run_id' in request else None
                            self.owner = writer
                        result = {'ready': True}
                    elif op == 'read_photo':
                        result, raw = await self.read_confirmed(str(UUID(request['capture_id'])))
                    elif self.owner is not writer:
                        raise RuntimeError('请先获取 C12 动作槽')
                    elif op == 'pose':
                        result = self.pose(request['action_id'], request['target'])
                    else:
                        capture_id = str(UUID(request['capture_id']))
                        if op == 'capture':
                            result = await self.capture(capture_id)
                        elif op == 'result':
                            result = await self.result(capture_id)
                        else:
                            raise ValueError('未知 C12 操作')
                    response = {'result': result}
                except (KeyError, TypeError, ValueError, OSError, EOFError, RuntimeError, protocol.ControlError) as error:
                    response = {'error': str(error)}
                writer.write(json.dumps(response, ensure_ascii=False).encode() + b'\n')
                if raw is not None:
                    writer.write(raw)
                await writer.drain()
        except (OSError, ValueError):
            pass
        finally:
            self.connections.discard(writer)
            writer.close()
            if self.owner is writer:
                if self.pose_task:
                    self.pose_task.cancel()
                    await asyncio.gather(self.pose_task, return_exceptions=True)
                if self.photo_task:
                    await asyncio.gather(self.photo_task, return_exceptions=True)
                self.pose_task = self.active_pose = self.owner = None
                self.run_id = self.stable_action = None
                self.captures.clear()


def main():
    config = json.loads(Path(os.environ['PCB_C12_AGENT_CONFIG']).read_text(encoding='utf-8'))
    agent.HardwareDriver = lambda: MissionDriver(config)
    agent.main()


if __name__ == '__main__':
    main()
