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

from webcontrol import agent, protocol
from .c12_ftp import download
from webcontrol.control import HardwareDriver

from pcb.pcb_log import PcbLog
from pcb.config_model import defaults, load_profile, merge, shutter_retry_options, validate_logging, validate_number
from pcb.c12_task_protocol import PROTOCOL_VERSION, REQUEST_LINE_BYTES, decode_request, encode


def angle_packet(template, angle):
    frame = template.replace('{angle}', f'{round(angle * 100) & 0xffff:04X}').encode('ascii')
    return frame + f'{sum(frame) & 255:02X}'.encode('ascii')


class PoseUnstable(protocol.ControlError):
    """Only raised by the mission gate before a transport write."""


class MissionDriver(HardwareDriver):
    def __init__(self, config):
        super().__init__()
        self.config = config
        self.shutter_retry = shutter_retry_options(config)
        validate_number('attitude_retry_s', config.get('attitude_retry_s', 1), .001, None, False, 1)
        self.socket_path = Path(config['socket'])
        self.receipts = Path(config.get('media_receipts', '/home/neardi/c12-platform/state/pcb-photo-receipts'))
        self.server = self.owner = self.pose_task = self.attitude_task = None
        self.active_pose = None
        self.run_id = None
        self.last_pose_frame = None
        self.last_pose_timestamp = None
        self.last_pose_reference = None
        self.last_command_id = None
        self.stable_action = None
        log_config = config.get('logging')
        if log_config:
            log_config = merge(defaults()['logging'], log_config)
            validate_logging(log_config)
        self.journal = PcbLog(log_config['device_id'], log_config['spool'], log_config) if log_config else None
        self.captures = {}
        self.connections = set()
        self.templates = {'yaw': '#TPUG6wGAY{angle}10', 'pitch': config.get('pitch_template')}
        if self.templates['pitch'] and not re.fullmatch(
                r'#[A-Za-z0-9]{9}\{angle\}[A-F0-9]{2}', self.templates['pitch']):
            raise ValueError('板载 pitch_template 格式无效')

    def prime(self):
        """The gimbal pushes GAC only to the board port that spoke last, so the task
        socket has to send one read-only query before passive attitude can arrive."""
        self.send_probe(protocol.PALETTE_GET)

    async def keep_attitude(self):
        while True:
            await asyncio.sleep(self.config.get('attitude_retry_s', 1))
            if not self.pose_feedback[0] or time.monotonic() - self.pose_feedback[0] > self.config['pose_max_age_s']:
                self.prime()

    async def start(self):
        self.receipts.mkdir(mode=0o700, parents=True, exist_ok=True)
        await super().start()
        if stat.S_IMODE(self.socket_path.parent.stat().st_mode) & 0o022:
            raise ValueError('C12 Socket 目录须由服务用户控制')
        self.server = await asyncio.start_unix_server(self.handle_task, path=self.socket_path, limit=REQUEST_LINE_BYTES)
        self.socket_path.chmod(0o660)
        self.prime()
        self.attitude_task = asyncio.create_task(self.keep_attitude())

    async def close(self):
        if self.attitude_task:
            self.attitude_task.cancel()
            await asyncio.gather(self.attitude_task, return_exceptions=True)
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
        timestamp = dict(utc_time=datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                         monotonic_time=int((time.monotonic() - self.journal.started) * 1000)) if self.journal else None
        prior = self.pose_feedback[0]
        super().datagram_received(packet, address)
        peer = address[0] + ':' + str(address[1])
        if self.pose_feedback[0] != prior:
            self.last_pose_frame = packet
            self.last_pose_timestamp = timestamp
            self.last_pose_reference = None
            values = dict(zip(('yaw', 'pitch', 'roll'), self.pose_feedback[1][-1][1]))
            if self.journal:
                self.journal.record('c12', 'TELEMETRY', 'RX',
                                    dict(values, peer=peer, message_type='GAC', check_status='VALID'),
                                    execution_id=self.run_id, raw=packet, group=(peer, 'GAC'), timestamp=timestamp)
        elif self.journal:
            reply = protocol.parse_palette(packet) or protocol.parse_zoom(packet)
            valid = protocol.checksum_valid(packet)
            kind = 'REPLY_FRAME' if reply is not None else 'DIAGNOSTIC'
            header = re.match(rb'#[A-Za-z]{4}[0-9A-F][rw][A-Z]{3}', packet)
            message_type = header[0].decode('ascii') if header else 'UNKNOWN'
            data = dict(reply or {}, peer=peer, check_status='VALID' if valid else 'INVALID',
                        message_type=message_type)
            if reply is None:
                data['reason'] = 'UNKNOWN_MESSAGE' if valid else 'CRC_ERROR' if header else 'FRAMING_ERROR'
            self.journal.record('c12', kind, 'RX', data, execution_id=self.run_id,
                                action_id=self.last_command_id if reply is not None else None, raw=packet,
                                group=None if reply is not None else (peer, data['message_type'], valid),
                                timestamp=timestamp)

    def pose_evidence(self, action_id):
        if not self.journal or not self.last_pose_frame:
            return []
        if self.last_pose_reference is None:
            values = dict(zip(('yaw', 'pitch', 'roll'), self.pose_feedback[1][-1][1]))
            self.last_pose_reference = self.journal.record(
                'c12', 'POSE_EVIDENCE', 'RX', dict(values, check_status='VALID', message_type='GAC'),
                execution_id=self.run_id, action_id=action_id, raw=self.last_pose_frame,
                timestamp=self.last_pose_timestamp)
        return [self.last_pose_reference] if self.last_pose_reference is not None else []

    async def execute(self, envelope):
        if self.owner:
            raise protocol.ControlError('device_busy', 'PCB 任务正在使用 C12 动作槽', 409)
        return await super().execute(envelope)

    def ready(self):
        if not self.templates['pitch']:
            raise RuntimeError('板载配置缺少已验证的 C12 绝对俯仰报文')
        if not self.pose_feedback[0] or time.monotonic() - self.pose_feedback[0] > self.config['pose_max_age_s']:
            self.prime()
            raise RuntimeError('板端未收到新鲜 C12 姿态')
        if self.owner or self.action_pending:
            raise RuntimeError('C12 动作槽被占用')

    def stable(self, after, targets):
        return self.pose_failure(after, targets) is None

    def pose_failure(self, after, targets):
        now = time.monotonic()
        latest, history = self.pose_feedback
        cfg = self.config
        if not latest or now - latest > cfg['pose_max_age_s']:
            return dict(reason='stale', age_s=now - latest if latest else None,
                        limit_s=cfg['pose_max_age_s'])
        samples = [(tick, values) for tick, values in history
                   if tick > after and now - tick <= cfg['pose_window_s']]
        span = samples[-1][0] - samples[0][0] if samples else 0
        stats = dict(samples=len(samples), span_s=span, age_s=now - latest)
        if len(samples) < cfg['pose_min_samples']:
            return dict(stats, reason='samples', minimum=cfg['pose_min_samples'])
        if span < cfg['pose_span_s']:
            return dict(stats, reason='span', minimum_s=cfg['pose_span_s'])
        for axis, values in zip(('yaw', 'pitch', 'roll'), zip(*(sample[1] for sample in samples))):
            drift = max(values) - min(values)
            error = max(abs(value - targets[axis]) for value in values) if axis in targets else None
            if drift > cfg['pose_drift_deg'] or (error is not None and error > cfg['pose_error_deg']):
                return dict(stats, reason='drift' if drift > cfg['pose_drift_deg'] else 'error',
                            axis=axis, drift_deg=drift, error_deg=error, target_deg=targets.get(axis),
                            drift_limit_deg=cfg['pose_drift_deg'], error_limit_deg=cfg['pose_error_deg'])
        return None

    async def move(self, targets):
        for axis, value in targets.items():
            sent = time.monotonic()
            deadline = sent + self.config['axis_timeout_s']
            self.send_frame(angle_packet(self.templates[axis], value),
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
        values = dict(zip(('yaw', 'pitch', 'roll'), self.pose_feedback[1][-1][1]))
        if self.journal and self.stable_action != action_id:
            related = self.pose_evidence(action_id)
            self.journal.record('c12', 'POSE_STABLE_FRAME', 'RX', dict(values, target=targets),
                                execution_id=self.run_id, action_id=action_id, related_records=related)
            self.stable_action = action_id
        return {'stable': True, 'feedback': True, **values}

    def check_shutter_pose(self, envelope, stage):
        reader = envelope.get('mission_reader')
        if reader is not None and (reader.at_eof() or reader.exception() is not None):
            raise protocol.ControlError('task_closed', 'C12 拍照请求连接已断开', 409)
        failure = self.pose_failure(*envelope['mission_pose'])
        if failure:
            if self.journal:
                self.journal.record('c12', 'SHUTTER_POSE_UNSTABLE', 'LOCAL',
                                    dict(failure, stage=stage, retry=envelope['retry']),
                                    execution_id=self.run_id, action_id=envelope['id'])
            raise PoseUnstable('pose_unstable', '快门前 C12 姿态已失稳', 409)

    def before_frame_send(self, packet, envelope):
        if packet == protocol.CAPTURE and 'mission_pose' in envelope:
            self.check_shutter_pose(envelope, 'before_send')

    def after_frame_send(self, packet, envelope):
        self.last_command_id = envelope.get('id')
        if self.journal:
            kind = 'SHUTTER_FRAME' if packet == protocol.CAPTURE else 'COMMAND_FRAME'
            related = self.pose_evidence(envelope.get('id')) if packet == protocol.CAPTURE else []
            self.journal.record('c12', kind, 'TX', envelope.get('mission_angle', {'priming': True} if envelope.get('priming') else {}),
                                execution_id=self.run_id, action_id=envelope.get('id'), raw=packet, related_records=related)

    async def capture(self, capture_id, reader=None):
        if capture_id in self.captures:
            if 'sent' not in self.captures[capture_id]:
                raise RuntimeError('C12 快门发送结果待核对')
            return self.captures[capture_id]['sent']
        if not self.pose_task or not self.pose_task.done():
            raise RuntimeError('C12 尚未到位')
        after, targets = self.pose_task.result(), self.active_pose[1]
        record = self.captures[capture_id] = {}
        envelope = {
            'id': capture_id, 'expires_tick': time.monotonic() + self.config['capture_request_s'],
            'mission_pose': (after, targets), 'mission_reader': reader, 'retry': 0,
        }
        while True:
            try:
                self.check_shutter_pose(envelope, 'before_baseline')
                reply = await self.capture_once(envelope)
                break
            except PoseUnstable:
                # Only the two pre-write gates raise this. Never replay an uncertain write.
                now = time.monotonic()
                policy = self.shutter_retry
                interval = policy['interval_s']
                if not envelope['retry']:
                    envelope['expires_tick'] = min(envelope['expires_tick'], now + policy['window_s'])
                if envelope['retry'] >= policy['max_retries'] or now + interval >= envelope['expires_tick']:
                    raise
                envelope['retry'] += 1
                await asyncio.sleep(interval)
                if time.monotonic() >= envelope['expires_tick']:
                    raise
        if not reply.get('capture_sent'):
            raise RuntimeError('C12 快门发送结果待核对')
        record['sent'] = {'command_id': capture_id, 'captured_at': datetime.now(timezone.utc).isoformat()}
        return record['sent']

    async def result(self, capture_id):
        record = self.captures[capture_id]
        if 'file' not in record:
            if self.photo_result()['command_id'] != capture_id:
                raise RuntimeError('C12 成片命令不匹配')
            await self.wait_photo_completion()
            photo = self.photo_result()
            if photo['state'] != 'confirmed':
                raise RuntimeError('C12 TF 卡成片未确认')
            file = {'filename': photo['basename'], 'size_bytes': photo['bytes']}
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
                    request = decode_request(line)
                    op = request['op']
                    if op == 'negotiate':
                        versions = request.get('versions')
                        if not isinstance(versions, list) or not any(
                                type(version) is int and version == PROTOCOL_VERSION for version in versions):
                            raise ValueError('不支持的 C12 协议版本')
                        result = {'version': PROTOCOL_VERSION}
                    elif op in ('check', 'acquire'):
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
                            result = await self.capture(capture_id, reader)
                        elif op == 'result':
                            result = await self.result(capture_id)
                        else:
                            raise ValueError('未知 C12 操作')
                    response = {'result': result}
                except (KeyError, TypeError, ValueError, OSError, EOFError, RuntimeError, protocol.ControlError) as error:
                    response = {'error': str(error)}
                writer.write(encode(response))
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
                try:
                    await self.wait_photo_completion()
                finally:
                    self.pose_task = self.active_pose = self.owner = None
                    self.run_id = self.stable_action = None
                    self.last_command_id = self.last_pose_reference = None
                    self.captures.clear()


def main():
    config = load_profile(Path(os.environ['PCB_C12_AGENT_CONFIG']), agent=True)
    agent.main(driver_factory=lambda: MissionDriver(config))


if __name__ == '__main__':
    main()
