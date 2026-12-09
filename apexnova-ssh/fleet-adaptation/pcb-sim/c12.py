"""C12 mission client. The board agent owns the camera UDP connection."""
import hashlib
import json
import socket
from concurrent.futures import ThreadPoolExecutor


def device_target(target, config):
    north = config.get('north_offset_deg')
    if type(north) not in (int, float) or not 0 <= north < 360:
        raise ValueError('gimbal.c12.north_offset_deg 须为 0 至小于 360 的实测真北角')
    device = {'yaw': round((target['yaw_deg'] - north + 180) % 360 - 180, 2),
              'pitch': round(-target['pitch_deg'], 2)}
    for axis, value in device.items():
        minimum, maximum = config[axis + '_limits_deg']
        if not minimum <= value <= maximum:
            raise ValueError(f'C12 {axis} 目标 {value}° 超出设备行程 {minimum}° 至 {maximum}°')
    return device


class C12Camera:
    def __init__(self, config, directory, event):
        self.config, self.directory, self.event = config, directory, event
        self.connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.connection.settimeout(config['request_timeout_s'])
        try:
            self.connection.connect(str(config['socket']))
            self.io = self.connection.makefile('rwb')
            self.exchange('acquire')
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
                C12Camera.call(stream, 'check')

    @staticmethod
    def call(stream, op, **details):
        stream.write(json.dumps(dict(op=op, **details), allow_nan=False).encode() + b'\n')
        stream.flush()
        line = stream.readline(64 * 1024 + 1)
        if not line.endswith(b'\n') or len(line) > 64 * 1024:
            raise RuntimeError('C12 板端代理响应无效或断开')
        response = json.loads(line)
        if 'error' in response:
            raise RuntimeError(response['error'])
        return response['result']

    def exchange(self, op, **details):
        return self.call(self.io, op, **details)

    def request(self, op, **details):
        if op == 'pose':
            target = device_target(details['target'], self.config)
            result = self.exchange('pose', target=target, action_id=details['action_id'])
            if result.get('feedback'):
                result['yaw_deg'] = round((result['yaw'] + self.config['north_offset_deg']) % 360, 2)
                result['pitch_deg'] = -result['pitch']
            return result
        if op != 'capture':
            raise ValueError('未知 C12 动作')
        return self.capture(**details)

    def capture(self, capture_id, pose, context):
        result = self.exchange('capture', capture_id=capture_id)
        self.event('SHUTTER', capture_id=capture_id, camera_command_id=result['command_id'], **context)
        confirmed = self.exchange('result', capture_id=capture_id)
        self.event('PHOTO_CONFIRMED', capture_id=capture_id, camera_command_id=result['command_id'],
                   storage='camera_tf', filename=confirmed['filename'], size_bytes=confirmed['size_bytes'], **context)
        size = confirmed['size_bytes']
        if type(size) is not int or not 0 < size <= self.config['max_image_bytes']:
            raise RuntimeError('C12 成片大小超过限制')
        path = self.directory / (capture_id + '.jpg')
        temporary = path.with_suffix('.tmp')
        try:
            for attempt in range(2):
                try:
                    self.exchange('read_photo', capture_id=capture_id)
                    break
                except RuntimeError:
                    if attempt:
                        raise
            jpeg = self.io.read(size)
            if len(jpeg) != size or not jpeg.startswith(b'\xff\xd8') or not jpeg.endswith(b'\xff\xd9'):
                raise RuntimeError('C12 返回的文件不是完整 JPEG')
            temporary.write_bytes(jpeg)
            temporary.replace(path)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return dict(capture_id=capture_id, filename=confirmed['filename'], captured_at=result['captured_at'],
                    pose=pose, sha256=hashlib.sha256(jpeg).hexdigest(), size_bytes=size)

    def close(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.executor.shutdown()
        self.io.close()
        self.connection.close()
