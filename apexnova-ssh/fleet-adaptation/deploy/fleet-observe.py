"""Measure all cameras and world time, saving one lossless sensor image each."""
import hashlib
import json
from pathlib import Path
import struct
import threading
import time
import zlib
from gz.transport13 import Node
from gz.msgs10.image_pb2 import Image
from gz.msgs10.world_stats_pb2 import WorldStatistics

root = Path('/home/sim/ardupilot-gazebo/config/fleet')
config = json.loads((root/'runtime.json').read_text())
records = {v['name']: [] for v in config['vehicles']}
images = {}
stats = []
callbacks = []
node = Node()
started = time.monotonic()


def camera(name):
    def receive(msg):
        stamp = msg.header.stamp.sec + msg.header.stamp.nsec / 1e9
        records[name].append((time.monotonic(), stamp))
        if name not in images:
            images[name] = (msg.width, msg.height, msg.step, msg.pixel_format_type, bytes(msg.data))
    return receive


for vehicle in config['vehicles']:
    callback = camera(vehicle['name'])
    callbacks.append(callback)
    assert node.subscribe(Image, vehicle['camera_topic'], callback)


def stat(msg):
    stats.append((msg.sim_time.sec + msg.sim_time.nsec/1e9, msg.real_time.sec + msg.real_time.nsec/1e9))


assert node.subscribe(WorldStatistics, '/world/iris_runway/stats', stat)
time.sleep(30)
out = {'duration_s': time.monotonic()-started, 'cameras': {}}
for name, frames in records.items():
    if len(frames)<2:
        raise RuntimeError('No image stream for ' + name)
    width,height,step,pixel,raw = images[name]
    if pixel != 3 or len(raw) != width*height*3 or step!=width*3:
        raise RuntimeError('Unexpected camera image layout')
    def chunk(kind, data):
        return struct.pack('!I',len(data))+kind+data+struct.pack('!I',zlib.crc32(kind+data)&0xffffffff)
    scan=b''.join(b'\0'+raw[y*step:(y+1)*step] for y in range(height))
    png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',width,height,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(scan))+chunk(b'IEND',b'')
    (root/(name+'-camera.png')).write_bytes(png)
    out['cameras'][name]={'frames':len(frames),'width':width,'height':height,'wall_fps':(len(frames)-1)/(frames[-1][0]-frames[0][0]),'simulation_fps':(len(frames)-1)/(frames[-1][1]-frames[0][1]),'sha256':hashlib.sha256(raw).hexdigest()}
if len(stats)<2:
    raise RuntimeError('No world statistics')
out['real_time_factor']=(stats[-1][0]-stats[0][0])/(stats[-1][1]-stats[0][1])
(root/'observation.json').write_text(json.dumps(out,indent=2)+'\n')
print(json.dumps(out,indent=2))
