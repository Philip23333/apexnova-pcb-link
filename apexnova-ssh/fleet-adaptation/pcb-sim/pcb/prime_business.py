"""Authenticated Prime connections for Registry operations and durable log delivery."""
import base64
import copy
import hmac
import json
import logging
import queue
import secrets
import threading
import time
from concurrent.futures import Future
from contextlib import closing
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import config_model, photo_retention, recording, media_storage

# Older C12 images predate the shared transport defaults. Keep their wire settings.
LOG_DEFAULTS = getattr(config_model, 'LOG_DEFAULTS', {'prime_ready_timeout_s': 5, 'prime_ack_timeout_s': 90})
PHOTO_CHUNK_KIB = getattr(config_model, 'PHOTO_CHUNK_KIB', 256)

LOG = logging.getLogger(__name__)


def mac(key, value):
    return hmac.digest(key, value.encode(), 'sha256')


class Session:
    def __init__(self, socket, channel, device, key):
        self.socket = socket
        self.device = device
        self.lock = threading.Lock()
        self.sent = self.received = 0
        nonce = secrets.token_hex(24)
        self.write('pcb.open', dict(id=device, role='board', nonce=nonce))
        challenge = self.read('pcb.challenge')['nonce']
        if len(challenge) != 48 or bytes.fromhex(challenge).hex() != challenge:
            raise ValueError('Invalid challenge')
        secret = mac(key, '\n'.join(('pcb-v1', channel, 'board', device, nonce, challenge)))
        self.up = AESGCM(mac(secret, 'up'))
        self.down = AESGCM(mac(secret, 'down'))
        self.write('pcb.auth', dict(proof=mac(secret, 'auth').hex()))
        if self.receive()['action'] != 'pcb.ready':
            raise ValueError('Invalid session')

    def read(self, action):
        envelope = json.loads(self.socket.recv())
        if envelope['action'] != action:
            raise ValueError('Unexpected envelope')
        return envelope['data']

    def write(self, action, data):
        self.socket.send(json.dumps(dict(action=action, data=data)))

    def send(self, body):
        payload = json.dumps(dict(body, device_id=self.device), allow_nan=False, separators=(',', ':')).encode()
        with self.lock:
            self.sent += 1
            encrypted = self.up.encrypt(self.sent.to_bytes(12, 'big'), payload, None)
            try:
                self.write('pcb.frame', dict(value=base64.b64encode(encrypted).decode()))
            except Exception:
                self.socket.shutdown()
                raise

    def receive(self):
        value = self.read('pcb.frame')['value']
        self.received += 1
        payload = self.down.decrypt(self.received.to_bytes(12, 'big'), base64.b64decode(value), None)
        body = json.loads(payload)
        if body['action'] != 'pcb.ready' and body['device_id'] != self.device:
            raise ValueError('Device mismatch')
        return body


class PrimeBusiness:
    def __init__(self, config, mode, log_settings=None, *, photo_chunk_kib=PHOTO_CHUNK_KIB, retention=None):
        self.retention = retention
        self.photo_chunk_bytes = photo_chunk_kib * 1024
        self.log_settings = log_settings or {}
        self.device = config['device_id']
        self.key = bytes.fromhex(config['key'])
        self.url = config['url'].rstrip('/')
        self.mode = mode
        self.control = self.data = None
        self.pending = {}
        self.events = queue.Queue(maxsize=256)
        self.connected = threading.Event()
        self.log_lock = threading.Lock()

    def start(self, registry):
        if self.device != registry.vehicle['device_id']:
            raise ValueError('Prime device mismatch')
        self.registry = registry
        registry.notify = self.notify
        if not getattr(registry, 'media_storage', None):
            threading.Thread(target=photo_retention.maintain, args=(registry, self.device, self.retention),
                             daemon=True, name='photo-retention').start()
        for channel in ('control', 'data'):
            threading.Thread(target=self.connect, args=(channel,), daemon=True, name='prime-' + channel).start()
        threading.Thread(target=self.publish, daemon=True, name='prime-events').start()

    def connect(self, channel):
        from websocket import create_connection

        while True:
            try:
                with closing(create_connection(self.url + '/' + channel, timeout=10, redirect_limit=0)) as socket:
                    session = Session(socket, channel, self.device, self.key)
                    socket.settimeout(45)
                    setattr(self, channel, session)
                    LOG.info('PCB Prime %s ready %s', channel, self.device)
                    if channel == 'data':
                        self.connected.set()
                    while True:
                        body = session.receive()
                        if channel == 'control':
                            session.send(self.command(body))
                        elif body['action'] == 'pcb.photo.request':
                            session.send(self.photo(body))
                        elif pending := self.pending.get(body.get('request_id')):
                            if not pending.done():
                                pending.set_result(body)
            except Exception as error:
                LOG.warning('PCB Prime %s disconnected: %s', channel, type(error).__name__)
            finally:
                setattr(self, channel, None)
                if channel == 'data':
                    self.connected.clear()
                    for pending in tuple(self.pending.values()):
                        if not pending.done():
                            pending.set_exception(ConnectionError('Prime disconnected'))
            time.sleep(3)

    def command(self, body):
        from .server import Conflict, Unavailable, MAX_REQUEST_BYTES
        action = body['action']
        reply = dict(request_id=body['request_id'], status=200)
        if action == 'pcb.config.request':
            return self.config_command(body, reply)
        if action == 'pcb.device.query':
            flight_info = {}
            if hasattr(self.registry, 'flight_status'):
                inhibited, ground = self.registry.flight_status()
                flight_info.update(flight_inhibited=inhibited, ground_confirmed=ground)
            return dict(reply, action='pcb.device.info', mode=self.mode, active=self.registry.active,
                        home=self.registry.vehicle.get('home'), mission_pack_version=2,
                        config_control=hasattr(self.registry, 'dashboard_config'),
                        task_recording=recording.available(getattr(getattr(self.registry, 'settings', None), 'recording', {})),
                        **flight_info)
        reply['action'] = 'pcb.run.ack' if action == 'pcb.run.submit' else 'pcb.run.snapshot'
        try:
            run_id = body['run_id']
            if action == 'pcb.run.submit':
                pack = body['mission_pack']
                if pack['run_id'] != run_id or pack['device_id'] != self.device:
                    raise ValueError('任务包身份不匹配')
                if len(json.dumps(pack, separators=(',', ':')).encode()) > MAX_REQUEST_BYTES:
                    raise ValueError('任务包过大')
                self.registry.start(pack)
            elif action == 'pcb.run.stop':
                self.registry.stop(run_id)
            elif action != 'pcb.run.query':
                raise ValueError('未知任务请求')
            with self.registry.lock:
                run = self.registry.runs.get(run_id)
                if not run or run['pack']['device_id'] != self.device:
                    return dict(reply, status=404, error='运行不存在')
                return dict(reply, snapshot=copy.deepcopy(self.registry.snapshot(run)))
        except (Conflict, Unavailable, RuntimeError) as error:
            reply.update(status=409, error=str(error))
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            reply.update(status=400, error=str(error))
        run_id = body.get('run_id')
        if action == 'pcb.run.submit' and isinstance(run_id, str):
            with self.registry.lock:
                if run_id not in self.registry.runs and self.registry.active is None:
                    reply.update(run_id=run_id, not_started=True)
        return reply

    def config_command(self, body, reply):
        from .dashboard_config import ConfigConflict

        reply['action'] = 'pcb.config.result'
        manager = getattr(self.registry, 'dashboard_config', None)
        if manager is None:
            return dict(reply, status=409, error='板端未启用分模块配置管理')
        op = body.get('op')
        try:
            if op == 'view':
                result = manager.view(body['tenant'])
            elif op == 'status':
                result = manager.status(body['tenant'], body['actor'], body['operation_id'])
            elif op == 'probe':
                result = manager.probe(body['rtsp_url'])
            elif op == 'apply':
                result = manager.apply(body)
            else:
                raise ValueError('未知配置请求')
            return dict(reply, result=result)
        except ConfigConflict as error:
            return dict(reply, status=409, error=str(error))
        except (KeyError, TypeError, ValueError) as error:
            return dict(reply, status=400, error=str(error) if isinstance(error, ValueError) else '配置请求格式错误')
        except OSError:
            LOG.exception('PCB configuration I/O failure')
            return dict(reply, status=503, error='板端配置文件读取或写入失败，请查询操作结果')

    def notify(self, run_id, event):
        try:
            self.events.put_nowait(dict(action='pcb.run.event', run_id=run_id, event=event))
        except queue.Full:
            # Periodic snapshot reconciliation covers gaps while the network is unavailable.
            pass

    def publish(self):
        while True:
            body = self.events.get()
            session = self.control
            if session:
                try:
                    session.send(body)
                except Exception as error:
                    LOG.warning('PCB event deferred: %s', type(error).__name__)

    def photo(self, body):
        reply = dict(action='pcb.photo.chunk', request_id=body['request_id'])
        try:
            run_id = str(UUID(body['run_id']))
            capture = str(UUID(body['capture_id']))
            offset = body['offset']
            if body.get('media_type') == 'video':
                return self.video(reply, run_id, capture, offset, body.get('archive_sha256'))
            if 'archive_sha256' in body:
                try:
                    photo_retention.confirm(self.registry, self.device, run_id, capture, offset, body['archive_sha256'])
                except (KeyError, OSError, ValueError, TypeError, AttributeError):
                    return dict(reply, status=409, error='归档回执与板端记录不符')
                return dict(reply, status=200, retained=True, offset=offset, bytes='')
            with self.registry.lock:
                run = self.registry.runs[run_id]
                if run['pack']['device_id'] != self.device or not any(p['capture_id'] == capture for p in run['photos']):
                    raise KeyError(capture)
            with (media_storage.directory(self.registry, 'photo', run_id) / (capture + '.jpg')).open('rb') as image:
                image.seek(offset)
                chunk = image.read(self.photo_chunk_bytes)
            return dict(reply, status=200, offset=offset, bytes=base64.b64encode(chunk).decode())
        except (KeyError, OSError, ValueError, TypeError, OverflowError):
            return dict(reply, status=404, error='原图不存在')

    def video(self, reply, run_id, capture, offset, receipt):
        from .server import TERMINAL
        with self.registry.lock:
            run = self.registry.runs[run_id]
            if run['pack']['device_id'] != self.device or run['status'] not in TERMINAL:
                raise KeyError(capture)
            media = next((item for item in run.get('videos', []) if item['capture_id'] == capture), None)
            if media is None or type(offset) is not int or offset < 0:
                raise KeyError(capture)
        path = media_storage.directory(self.registry, 'video', run_id) / (capture + '.mp4')
        if receipt is not None:
            if receipt != media['sha256'] or offset != media['size_bytes']:
                return dict(reply, status=409, error='录像归档回执与板端记录不符')
            if getattr(self.registry, 'media_storage', None):
                if path.exists():
                    try:
                        photo_retention.confirm(self.registry, self.device, run_id, capture, offset, receipt, kind='video')
                    except (OSError, ValueError, KeyError):
                        return dict(reply, status=409, error='录像归档回执与板端文件不符')
            else:
                path.unlink(missing_ok=True)
            return dict(reply, status=200, retained=True, offset=offset, bytes='')
        if offset >= media['size_bytes']:
            raise ValueError('录像偏移超出范围')
        with path.open('rb') as stream:
            stream.seek(offset)
            chunk = stream.read(self.photo_chunk_bytes)
        return dict(reply, status=200, offset=offset, bytes=base64.b64encode(chunk).decode())

    def upload(self, batches):
        with self.log_lock:
            return self._upload(batches)

    def _upload(self, batches):
        if not self.connected.wait(self.log_settings.get('prime_ready_timeout_s', LOG_DEFAULTS['prime_ready_timeout_s'])):
            raise ConnectionError('Prime data offline')
        request = str(uuid4())
        future = Future()
        self.pending[request] = future
        try:
            self.data.send(dict(action='pcb.log.batch', request_id=request, batches=batches))
            reply = future.result(timeout=self.log_settings.get('prime_ack_timeout_s', LOG_DEFAULTS['prime_ack_timeout_s']))
            if reply['action'] != 'pcb.log.ack' or reply['status'] != 200:
                raise ConnectionError('Prime log status ' + str(reply['status']))
            return reply['acks']
        except Exception as error:
            raise ConnectionError(str(error) or type(error).__name__) from error
        finally:
            self.pending.pop(request, None)
