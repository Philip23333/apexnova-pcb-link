"""C12 mission client. The board agent owns the camera UDP connection."""
import hashlib
import socket
from time import monotonic, time
from concurrent.futures import ThreadPoolExecutor

from .c12_task_protocol import PHOTO_BLOCK_BYTES, encode, negotiate, read_response


def device_target(target, config):
    north = config.get('north_offset_deg')
    if type(north) not in (int, float) or not 0 <= north < 360:
        raise ValueError('gimbal.c12.north_offset_deg 须为 0 至小于 360 的实测真北角')
    if 'body_yaw_deg' in target:
        yaw = target['body_yaw_deg']
        if type(yaw) not in (int, float) or not -180 <= yaw <= 180:
            raise ValueError('C12 机头相对角无效')
    else:
        yaw = (target['yaw_deg'] - north + 180) % 360 - 180
    device = {'yaw': yaw, 'pitch': -target['pitch_deg']}
    for axis, value in device.items():
        minimum, maximum = config[axis + '_limits_deg']
        if not minimum <= value <= maximum:
            raise ValueError(f'C12 {axis} 目标 {value}° 超出设备行程 {minimum}° 至 {maximum}°')
    return {axis: round(value, 2) for axis, value in device.items()}


class C12Camera:
    uses_body_yaw = True
    requires_attitude = False
    deferred_media = True
    shutter_event = 'SHUTTER_INTENT'

    def exposure_time(self, photo):
        started, replied = photo['shutter_request_time'], photo['shutter_reply_time']
        if 0 <= replied - started <= self.config.get('exposure_reply_max_s', .6):
            return (started + replied) / 2
        return None

    def __init__(self, config, directory, event):
        self.config, self.directory, self.event = config, directory, event
        self.confirmation_wait_s = config['confirmation_wait_s']
        self.connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.connection.settimeout(config['request_timeout_s'])
        try:
            self.connection.connect(str(config['socket']))
            self.io = self.connection.makefile('rwb')
            negotiate(self.io)
            self.exchange('acquire', run_id=directory.name)
        except Exception:
            if hasattr(self, 'io'):
                self.io.close()
            self.connection.close()
            raise
        self.executor = ThreadPoolExecutor(max_workers=1)

    @staticmethod
    def check(config):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(config['request_timeout_s'])
            connection.connect(str(config['socket']))
            with connection.makefile('rwb') as stream:
                negotiate(stream)
                C12Camera.call(stream, 'check')

    @staticmethod
    def call(stream, op, **details):
        stream.write(encode(dict(op=op, **details)))
        stream.flush()
        return read_response(stream)

    def exchange(self, op, **details):
        return self.call(self.io, op, **details)

    def request(self, op, **details):
        if op == 'pose':
            target = device_target(details['target'], self.config)
            result = self.exchange('pose', target=target, action_id=details['action_id'])
            if result.get('feedback'):
                if 'body_yaw_deg' in details['target']:
                    result['body_yaw_deg'] = result['yaw']
                else:
                    result['yaw_deg'] = round((result['yaw'] + self.config['north_offset_deg']) % 360, 2)
                result['pitch_deg'] = -result['pitch']
            return result
        if op != 'capture':
            raise ValueError('未知 C12 动作')
        return self.capture(**details)

    def capture(self, capture_id, pose, context):
        started = time()
        result = self.exchange('capture', capture_id=capture_id)
        acknowledged = time()
        self.event('SHUTTER', capture_id=capture_id, camera_command_id=result['command_id'], **context)
        confirmed = self.exchange('result', capture_id=capture_id)
        photo = dict(capture_id=capture_id, filename=confirmed['filename'], captured_at=result['captured_at'],
                     pose=pose, size_bytes=confirmed['size_bytes'],
                     shutter_request_time=started, shutter_reply_time=acknowledged)
        self.event('PHOTO_CONFIRMED', capture_id=capture_id, camera_command_id=result['command_id'],
                   storage='camera_tf', filename=photo['filename'], size_bytes=photo['size_bytes'], **context)
        return photo

    def fetch(self, photo):
        return self.fetch_photo(self.config, self.directory, photo)

    @classmethod
    def fetch_photo(cls, config, directory, photo):
        capture_id, size = photo['capture_id'], photo['size_bytes']
        if type(size) is not int or not 0 < size <= config['max_image_bytes']:
            raise RuntimeError('C12 成片大小超过限制')
        path = directory / (capture_id + '.jpg')
        temporary = path.with_suffix('.tmp')
        deadline = monotonic() + config['capture_wait_s']
        try:
            for attempt in range(config.get('download_attempts', 2)):
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as transfer:
                        transfer.settimeout(config['request_timeout_s'])
                        transfer.connect(str(config['socket']))
                        with transfer.makefile('rwb') as stream:
                            negotiate(stream)
                            receipt = cls.call(stream, 'read_photo', capture_id=capture_id)
                            if receipt != {'filename': photo['filename'], 'size_bytes': size}:
                                raise RuntimeError('C12 成片凭据与任务记录不一致')
                            jpeg = bytearray()
                            while len(jpeg) < size:
                                remaining = deadline - monotonic()
                                if remaining <= 0:
                                    raise TimeoutError('C12 原图回传超时')
                                transfer.settimeout(min(config['request_timeout_s'], remaining))
                                chunk = stream.read1(min(PHOTO_BLOCK_BYTES, size - len(jpeg)))
                                if not chunk:
                                    break
                                jpeg.extend(chunk)
                            if len(jpeg) != size or not jpeg.startswith(b'\xff\xd8') or not jpeg.endswith(b'\xff\xd9'):
                                raise RuntimeError('C12 返回的文件不是完整 JPEG')
                    break
                except (OSError, RuntimeError):
                    if attempt + 1 >= config.get('download_attempts', 2) or monotonic() >= deadline:
                        raise
            if guard := config.get('write_guard'):
                guard('photo', size)
            temporary.write_bytes(jpeg)
            temporary.replace(path)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return dict(photo, sha256=hashlib.sha256(jpeg).hexdigest())

    def close(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.executor.shutdown()
        self.io.close()
        self.connection.close()
