"""Gazebo device-local gimbal commands, with joint feedback before accepting a pose.

One helper per camera session; stdout contains only JSON command results.
The mounted Iris model reverses pitch/yaw relative to the platform convention.
"""
import json
import math
import sys
import threading
import time

from gz.transport13 import Node
from gz.msgs10.double_pb2 import Double
from gz.msgs10.model_pb2 import Model


def main():
    prefix = sys.argv[1]
    if prefix not in ('/gimbal', '/gimbal/small', '/gimbal/large'):
        raise ValueError('Unknown simulation gimbal')
    node = Node()
    lock = threading.Condition()
    angles, updated = {}, 0

    def receive(model):
        nonlocal updated
        with lock:
            for joint in model.joint:
                angles[joint.name.split('::')[-1]] = joint.axis1.position
            updated = time.monotonic()
            lock.notify_all()

    if not node.subscribe(Model, prefix + '/joint_state', receive):
        raise ValueError('Cannot subscribe to gimbal joint state')
    publishers = {axis: node.advertise(prefix + '/cmd_' + axis, Double) for axis in ('roll', 'pitch', 'yaw')}
    for line in sys.stdin:
        try:
            config = json.loads(line)
            pitch, yaw = config['pitchDeg'], config['yawDeg']
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in (pitch, yaw)) or not -90 <= pitch <= 90 or not -180 <= yaw <= 180:
                raise ValueError('Invalid gimbal angle')
            target = dict(roll=0, pitch=-math.radians(pitch), yaw=-math.radians(yaw))
            # End stops are marginally inside ±pi in the model.
            target['yaw'] = max(-math.pi + .001, min(math.pi - .001, target['yaw']))
            began, stable = time.monotonic(), None
            while time.monotonic() - began < 6:
                for axis, value in target.items():
                    publishers[axis].publish(Double(data=value))
                with lock:
                    now = time.monotonic()
                    reached = updated > began and now - updated < .3 and all(
                        axis + '_joint' in angles and abs(angles[axis + '_joint'] - value) < math.radians(2)
                        for axis, value in target.items())
                    stable = (stable or now) if reached else None
                    if stable is not None and now - stable >= .2:
                        break
                    lock.wait(.05)
            else:
                raise ValueError('云台未在6秒内到达目标角度')
            print(json.dumps(dict(pitchDeg=-math.degrees(angles['pitch_joint']),
                                  yawDeg=-math.degrees(angles['yaw_joint']))), flush=True)
        except Exception as error:
            print(json.dumps(dict(error=str(error))), flush=True)


if __name__ == '__main__':
    main()
