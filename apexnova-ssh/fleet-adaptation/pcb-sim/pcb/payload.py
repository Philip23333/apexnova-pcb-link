"""Gazebo payload process. Requests and replies are newline-delimited JSON."""
import hashlib
import json
import math
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from gz.msgs10.double_pb2 import Double
from gz.msgs10.image_pb2 import Image as GazeboImage
from gz.msgs10.model_pb2 import Model
from gz.transport13 import Node
from PIL import Image
from .config_model import defaults

RGB_INT8 = 3
RGB_CHANNELS = 3
POSE_TOLERANCE_DEG = 2
JPEG_QUALITY = 90


def heading(vector):
    north, east, down = vector
    return math.degrees(math.atan2(east, north)) % 360, math.degrees(math.atan2(down, math.hypot(north, east)))


def direction(yaw, pitch):
    return math.cos(pitch) * math.cos(yaw), math.cos(pitch) * math.sin(yaw), math.sin(pitch)


def axes(attitude):
    r, p, y = (attitude[key] for key in ('roll', 'pitch', 'yaw'))
    cr, sr, cp, sp, cy, sy = math.cos(r), math.sin(r), math.cos(p), math.sin(p), math.cos(y), math.sin(y)
    return ((cp * cy, cp * sy, -sp),
            (sr * sp * cy - cr * sy, sr * sp * sy + cr * cy, sr * cp),
            (cr * sp * cy + sr * sy, cr * sp * sy - sr * cy, cr * cp))


def dot(left, right):
    return sum(a * b for a, b in zip(left, right))


class Payload:
    def __init__(self, prefix, topic, directory, settings=None):
        self.settings = settings or defaults()['gimbal']['simulation']
        self.directory = directory
        self.guard = threading.Condition()
        self.joints, self.frame, self.stable_since, self.results = None, None, None, {}
        self.node = Node()
        if not self.node.subscribe(Model, prefix + '/joint_state', self.on_joints):
            raise RuntimeError('无法订阅云台关节')
        if not self.node.subscribe(GazeboImage, topic, self.on_frame):
            raise RuntimeError('无法订阅相机画面')
        self.publishers = {axis: self.node.advertise(prefix + '/cmd_' + axis, Double)
                           for axis in ('yaw', 'pitch', 'roll')}

    def on_joints(self, message):
        angles = {j.name.split('::')[-1]: j.axis1.position for j in message.joint}
        if all(axis + '_joint' in angles for axis in self.publishers):
            with self.guard:
                self.joints = (time.monotonic(), angles)

    def on_frame(self, frame):
        if frame.pixel_format_type == RGB_INT8 and frame.step == frame.width * RGB_CHANNELS:
            with self.guard:
                self.frame = (time.monotonic(), frame.width, frame.height, frame.data)
                self.guard.notify_all()

    def pose(self, target, attitude):
        yaw, pitch = (math.radians(target[key]) for key in ('yaw_deg', 'pitch_deg'))
        basis = axes(attitude)
        relative_yaw, relative_pitch = heading(tuple(dot(axis, direction(yaw, pitch)) for axis in basis))
        relative_yaw = (relative_yaw + 180) % 360 - 180
        for axis, value in dict(yaw=-relative_yaw, pitch=relative_pitch, roll=0).items():
            self.publishers[axis].publish(Double(data=max(-3.14, min(3.14, math.radians(value)))))
        now = time.monotonic()
        with self.guard:
            joints = self.joints
        if not joints or now - joints[0] > self.settings['joint_max_age_s']:
            self.stable_since = None
            return {'stable': False, 'feedback': False}
        values = joints[1]
        relative = direction(-values['yaw_joint'], values['pitch_joint'])
        actual_yaw, actual_pitch = heading(tuple(dot(axis, relative) for axis in zip(*basis)))
        yaw_error = (actual_yaw - target['yaw_deg'] + 180) % 360 - 180
        pitch_error = abs(actual_pitch - target['pitch_deg'])
        # The pointing direction has no azimuth at either vertical pole.
        vertical = abs(target['pitch_deg']) == 90
        within = pitch_error <= POSE_TOLERANCE_DEG and (vertical or abs(yaw_error) <= POSE_TOLERANCE_DEG)
        self.stable_since = (self.stable_since or now) if within else None
        return dict(yaw_deg=round(actual_yaw, 2), pitch_deg=round(actual_pitch, 2),
                    stable=within and now - self.stable_since >= self.settings['stable_s'], feedback=True)

    def capture(self, capture_id, pose):
        capture_id = str(UUID(capture_id))
        if capture_id in self.results:
            return self.results[capture_id]
        request_at = time.monotonic()
        with self.guard:
            if not self.guard.wait_for(lambda: self.frame and self.frame[0] > request_at, timeout=self.settings['frame_wait_s']):
                raise RuntimeError('快门后未收到新画面')
            exposure, width, height, data = self.frame
        captured_at = datetime.fromtimestamp(time.time() - (time.monotonic() - exposure), timezone.utc)
        path = self.directory / (capture_id + '.jpg')
        temporary = path.with_suffix('.tmp')
        Image.frombytes('RGB', (width, height), data).save(temporary, format='JPEG', quality=JPEG_QUALITY)
        temporary.replace(path)
        result = dict(capture_id=capture_id, filename=path.name, captured_at=captured_at.isoformat(),
                      pose=pose, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), size_bytes=path.stat().st_size)
        self.results[capture_id] = result
        return result


def main():
    payload = Payload(sys.argv[1], sys.argv[2], Path(sys.argv[3]), json.loads(sys.argv[4]) if len(sys.argv) > 4 else None)
    print(json.dumps({'ready': True}), flush=True)
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if request['op'] == 'pose':
                result = payload.pose(request['target'], request['attitude'])
            elif request['op'] == 'capture':
                result = payload.capture(request['capture_id'], request['pose'])
            elif request['op'] == 'result':
                result = payload.results.get(request['capture_id'])
            else:
                raise ValueError('吊舱请求类型无效')
            print(json.dumps({'result': result}), flush=True)
        except Exception as error:
            print(json.dumps({'error': str(error)}), flush=True)


if __name__ == '__main__':
    main()
