"""Simulation-side camera recording and capture, independent of observation streaming.

The API binds to loopback and is reached through the existing SSH connection.
Only configured Gazebo vehicles can be addressed. Media remains on this host
until the backend has checked its checksum and acknowledged the archive.
"""
import argparse
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import urlopen
from uuid import UUID

from camera_config import normalize_camera, raw_input_args, recording_args, scale_filter


def utc(ms=None):
    return datetime.fromtimestamp((ms if ms is not None else time.time() * 1000) / 1000,
                                  timezone.utc).isoformat(timespec='milliseconds')


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    os.replace(temporary, path)


def checksum(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(256*1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def probe(path):
    info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=width,height,avg_frame_rate:format=duration', '-of', 'json', str(path)], timeout=15))
    stream = info['streams'][0]
    return info, dict(width=stream['width'], height=stream['height'])


def request_json(url):
    with urlopen(url, timeout=3) as response:
        return json.load(response)


def distance(a, b):
    lat1, lon1 = map(math.radians, a[:2])
    lat2, lon2 = map(math.radians, b[:2])
    h = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2
    return 6371008.8 * 2 * math.asin(min(1, math.sqrt(h)))


class AdapterFeed:
    """Reuse loopback-only adapter APIs via one persistent docker-exec pipe per vehicle."""
    def __init__(self, container, port):
        self.container, self.port = container, port
        self.lock, self.process = threading.Lock(), None

    def request(self, endpoint, cursor=None, payload=None):
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                script = '''import sys,json,urllib.request
for line in sys.stdin:
 try:
  request=json.loads(line)
  payload=request.get('payload')
  data=json.dumps(payload).encode() if payload is not None else None
  query=urllib.request.Request('http://127.0.0.1:PORT/api/'+request['endpoint'], data=data,
      headers={'Content-Type':'application/json'} if data is not None else {})
  with urllib.request.urlopen(query,timeout=3) as response: data=json.load(response)
  cursor=request.get('cursor')
  if isinstance(data,list) and cursor is not None: data=[v for i,v in enumerate(data) if i in (0,len(data)-1) or v['id']>cursor]
  print(json.dumps({'data':data}),flush=True)
 except Exception as error: print(json.dumps({'error':str(error)}),flush=True)
'''.replace('PORT', str(self.port))
                self.process = subprocess.Popen(['docker', 'exec', '-i', self.container, 'python3', '-u', '-c', script],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                self.responses = queue.Queue()
                process, responses = self.process, self.responses
                def read():
                    for line in process.stdout:
                        responses.put(line)
                    responses.put(None)
                threading.Thread(target=read, daemon=True).start()
            try:
                self.process.stdin.write(json.dumps(dict(endpoint=endpoint, cursor=cursor, payload=payload))+'\n')
                self.process.stdin.flush()
                line = self.responses.get(timeout=6)
                if line is None:
                    raise ValueError('本地飞控媒体事件通道断开')
                response = json.loads(line)
                if 'error' in response:
                    raise ValueError(response['error'])
                return response['data']
            except Exception:
                self.process.terminate()
                self.process = None
                raise

    def close(self):
        if self.process is not None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()


class Camera:
    """A separate Gazebo subscription; viewer stop commands cannot terminate it."""
    def __init__(self, vehicle, config, directory, index):
        self.vehicle, self.config, self.directory = vehicle, config, directory
        self.latest = None
        self.last_at = 0
        self.error = ''
        self.closed = False
        self.stopping = threading.Event()
        self.camera = normalize_camera(config['camera'])
        self.gimbal = None
        source = self.camera['source']
        self.width, self.height = source['width'], source['height']
        if shutil.disk_usage(directory).free < config.get('minimum_free_bytes', 512 * 1024 * 1024):
            raise ValueError('仿真机载存储空间不足')
        self.log = (directory / 'recorder.log').open('ab')
        self.cleanup_reader()
        self.encoder = subprocess.Popen([
            'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
            *raw_input_args(source), *recording_args(self.camera),
            '-f', 'segment', '-segment_time', str(config.get('segment_seconds', 300)),
            '-segment_format', 'mp4', '-reset_timestamps', '1',
            '-segment_format_options', 'movflags=+frag_keyframe+empty_moov+default_base_moof',
            '-segment_start_number', str(index), str(directory / 'segment_%06d.mp4')],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.log)
        try:
            self.reader = subprocess.Popen([
                'docker', 'exec', '-e', 'GZ_PARTITION=' + config.get('gz_partition', 'stage-ardupilot-server-20261102'),
                '-e', 'GZ_IP=127.0.0.1', '-e', 'CAMERA_TOPIC=' + vehicle['camera_topic'],
                '-e', f'CAMERA_WIDTH={self.width}', '-e', f'CAMERA_HEIGHT={self.height}',
                config.get('container', 'apexnova-drone-sim'), 'python3', '-u',
                '/home/sim/ardupilot-gazebo/config/platform-camera/camera-frames.py',
                '--media-run=' + directory.name], stdout=subprocess.PIPE, stderr=self.log)
            self.thread = threading.Thread(target=self.read_frames, daemon=True)
            self.thread.start()
            deadline = time.monotonic() + 8
            while self.latest is None and not self.error and time.monotonic() < deadline:
                self.stopping.wait(.05)
            if self.latest is None or self.encoder.poll() is not None:
                raise ValueError('仿真相机未提供有效画面')
        except Exception:
            self.close()
            raise

    def read_frames(self):
        try:
            count = self.width * self.height * 3
            while not self.stopping.is_set():
                frame = bytearray()
                while len(frame) < count:
                    data = self.reader.stdout.read(count - len(frame))
                    if not data:
                        raise ValueError('仿真相机图像读取中断')
                    frame.extend(data)
                self.latest, self.last_at = bytes(frame), time.time()
                self.encoder.stdin.write(frame)
        except Exception as error:
            if not self.stopping.is_set():
                self.error = str(error)

    def photo(self, path):
        frame, captured = self.latest, self.last_at
        if frame is None or time.time() - captured > 2:
            raise ValueError('机载相机画面已过期，未补拍旧航点')
        result = subprocess.run([
            'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
            *raw_input_args(self.camera['source']), '-vf', scale_filter(self.camera['photo']),
            '-frames:v', '1', '-q:v', str(self.camera['photo']['jpeg_quality']), '-f', 'image2', str(path)],
            input=frame, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=8)
        if result.returncode or not path.is_file() or not path.stat().st_size:
            raise ValueError('机载照片编码失败')
        return utc(captured * 1000)

    def apply_gimbal(self, config):
        if self.gimbal is None or self.gimbal.poll() is not None:
            self.gimbal = subprocess.Popen([
                'docker', 'exec', '-i', '-e', 'GZ_PARTITION=' + self.config.get('gz_partition', 'stage-ardupilot-server-20261102'),
                '-e', 'GZ_IP=127.0.0.1', self.config.get('container', 'apexnova-drone-sim'),
                'python3', '-u', '/home/sim/ardupilot-gazebo/config/platform-camera/gimbal-control.py',
                self.vehicle['gimbal_prefix']], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=self.log, text=True)
            self.gimbal_responses = queue.Queue()
            process, responses = self.gimbal, self.gimbal_responses
            def read():
                for line in process.stdout:
                    responses.put(line)
                responses.put(None)
            threading.Thread(target=read, daemon=True).start()
        self.gimbal.stdin.write(json.dumps(config) + '\n')
        self.gimbal.stdin.flush()
        try:
            line = self.gimbal_responses.get(timeout=8)
            if line is None:
                raise ValueError('云台控制通道断开')
            result = json.loads(line)
            if result.get('error'):
                raise ValueError(result['error'])
        except queue.Empty:
            self.gimbal.terminate()
            raise ValueError('云台控制反馈超时')
        # Capture only a frame received after the joints have settled.
        settled = time.time()
        deadline = time.monotonic() + 2
        while self.last_at <= settled and not self.error and time.monotonic() < deadline:
            self.stopping.wait(.02)
        if self.last_at <= settled:
            raise ValueError('云台调整后未收到新画面')
        return result

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.stopping.set()
        if self.gimbal is not None:
            try:
                self.gimbal.stdin.close()
                self.gimbal.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                self.gimbal.terminate()
        reader = getattr(self, 'reader', None)
        if reader is not None:
            reader.terminate()
            try:
                reader.wait(timeout=6)
            except subprocess.TimeoutExpired:
                reader.kill()
                reader.wait()
            # docker exec's client can exit before its container process. Match this run only.
            self.cleanup_reader()
        if getattr(self, 'thread', None):
            self.thread.join(timeout=3)
        if self.encoder.stdin:
            try:
                self.encoder.stdin.close()
            except (OSError, ValueError):
                pass
        try:
            self.encoder.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.encoder.kill()
            self.encoder.wait()
        self.log.close()

    def cleanup_reader(self):
        try:
            subprocess.run(['docker', 'exec', self.config.get('container', 'apexnova-drone-sim'),
                            'pkill', '-f', '^python3 -u .*/camera-frames.py --media-run=' + self.directory.name + '$'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        except subprocess.TimeoutExpired:
            self.error = '机载相机订阅进程清理超时'


class Session:
    def __init__(self, agent, directory, state):
        self.agent, self.directory, self.state = agent, directory, state
        self.lock = threading.RLock()
        self.camera = None
        self.heartbeat = self.landed = None
        self.telemetry_at = 0
        self.position = None
        self.mode = 0
        self.gimbal_sequence = None
        self.gimbal_error = None
        self.position_frame = None
        self.loiter_reason = None

    def save(self):
        atomic_json(self.directory / 'manifest.json', self.state)

    def resume(self):
        if 'mediaConfig' not in self.state:
            self.state['mediaConfig'] = normalize_camera(self.agent.config['camera'])
            self.state['warnings'].append('旧运行未保存媒体配置，按当前部署参数续录')
        media_config = normalize_camera(self.state['mediaConfig'])
        if media_config['source'] != self.agent.config['camera']['source']:
            raise ValueError('运行期间采集源配置已变化，已保留原录像；请结束旧运行后创建新任务')
        existing = [int(p.stem.split('_')[1]) for p in self.directory.glob('segment_*.mp4')]
        # A restart creates a real recording gap. Leave an index gap so shared playback
        # does not infer a continuous capture timestamp across that interruption.
        index = max(existing) + 2 if existing else 0
        self.state.setdefault('epochs', []).append(dict(firstIndex=index, startedAt=utc()))
        self.save()
        config = {**self.agent.config, 'camera': media_config}
        self.camera = self.agent.camera_factory(self.agent.vehicles[self.state['deviceNo']], config,
                                                self.directory, index)
        if self.state.get('gimbal'):
            self.camera.apply_gimbal(self.state['gimbal'])
        self.state['status'] = 'RECORDING'
        self.save()

    def photo(self, seq, trigger, context=None, error=None):
        filename = f'waypoint-{seq+1}' + ('' if trigger == 'single' else '-' + trigger) + '.jpg'
        if any(f['filename'] == filename for f in self.state['files']):
            return
        record = dict(kind='PHOTO', filename=filename, sequence=seq, trigger=trigger,
                      capturedAt=utc(), sizeBytes=0, **(context or {}),
                      gimbal=self.state.get('gimbal'))
        try:
            if error:
                raise ValueError(error)
            record['capturedAt'] = self.camera.photo(self.directory / filename)
            _, dimensions = probe(self.directory / filename)
            record.update(sizeBytes=(self.directory / filename).stat().st_size,
                          sha256=checksum(self.directory / filename), **dimensions)
        except Exception as failure:
            record['error'] = str(failure)
        self.state['files'].append(record)
        if self.state.get('protocol') == 'VKFly' and not trigger.startswith('auto-missed'):
            self.report_capture(record, self.position_frame or {})

    def report_capture(self, record, p):
        gimbal = self.state.get('actualGimbal', {})
        heading = p.get('hdg', 65535)
        q = [0, 0, 0, 0]
        if heading != 65535 and 'pitchDeg' in gimbal and 'yawDeg' in gimbal:
            pitch = math.radians(gimbal['pitchDeg']) / 2
            yaw = math.radians(heading / 100 + gimbal['yawDeg']) / 2
            q = [math.cos(pitch)*math.cos(yaw), -math.sin(pitch)*math.sin(yaw),
                 math.sin(pitch)*math.cos(yaw), math.cos(pitch)*math.sin(yaw)]
        index = len([f for f in self.state['files'] if f['kind'] == 'PHOTO' and not f['trigger'].startswith('auto-missed')]) - 1
        try:
            self.agent.adapter(self.state['deviceNo'], 'camera-capture', None, dict(
                time_boot_ms=p.get('time_boot_ms', 0),
                time_utc=int(datetime.fromisoformat(record['capturedAt']).timestamp()*1_000_000),
                camera_id=0, lat=p.get('lat', 0), lon=p.get('lon', 0), alt=p.get('alt', 0),
                relative_alt=p.get('relative_alt', 0), q=q, image_index=index,
                capture_result=0 if record.get('error') else 1, file_url=''))
        except Exception as error:
            self.state['warnings'].append(f'照片 {index} 拍摄回报发送失败：{error}')

    def apply_gimbal(self, seq):
        if seq == self.gimbal_sequence:
            return self.gimbal_error
        config = self.state['waypoints'][seq].get('gimbal', {'action': 'NONE'})
        self.gimbal_sequence, self.gimbal_error = seq, None
        if config['action'] == 'NONE':
            return None
        try:
            actual = self.camera.apply_gimbal(config)
            self.state['gimbal'] = dict(config)
            self.state['actualGimbal'] = actual
            self.state.setdefault('gimbalActions', []).append(dict(sequence=seq, appliedAt=utc(), **actual))
        except Exception as error:
            self.gimbal_error = str(error)
            self.state['error'] = f'航点 {seq+1} 云台动作失败：{error}'
            self.state['warnings'].append(f'航点 {seq+1} 云台动作失败：{error}')
        return self.gimbal_error

    def event(self, item):
        if item.get('direction') == 'camera' and item.get('name') == 'WAYPOINT_REACHED':
            self.position_frame = item['payload'].get('position') or self.position_frame
            self.arrive(item['payload'].get('seq', -1), item['time'])
            return
        if item.get('direction') != 'uplink':
            return
        frame = item.get('payload', {})
        p = frame.get('payload', {})
        name = item.get('name')
        if name == 'HEARTBEAT':
            self.heartbeat = p
            self.mode = p.get('custom_mode', 0)
            self.telemetry_at = item['time']
            if p.get('base_mode', 0) & 128:
                self.state['sawArmed'] = True
            elif self.state.get('sawArmed') and self.landed == 1:
                self.state['finishRequested'] = True
        elif name == 'EXTENDED_SYS_STATE':
            self.landed = p.get('landed_state')
        elif name == 'VKFMU_STATUS':
            self.loiter_reason = p.get('loiter_reason')
        elif name == 'GLOBAL_POSITION_INT':
            self.position_frame = p
            here = (p['lat']/1e7, p['lon']/1e7, p.get('relative_alt', 0)/1000)
            auto = self.state.get('automatic', {})
            interval, mode = auto.get('interval', 0), auto.get('mode', 'STOP')
            # SitlCompatibility.vkMode maps ArduPilot AUTO to VKFLY mode 15.
            active = self.mode == 15 and interval > 0 and mode not in ('KEEP', 'STOP')
            if active and self.position is not None:
                elapsed = max(0, item['time'] - auto['lastAt'])/1000
                xy, z = distance(self.position, here), abs(self.position[2] - here[2])
                delta = elapsed if mode == 'TIME' else xy if mode == 'DISTANCE_XY' else z if mode == 'DISTANCE_Z' else math.hypot(xy, z)
                accumulated = auto.get('accumulated', 0) + delta
                crossed = min(100, int(accumulated / interval))
                if crossed:
                    ordinal = auto.get('ordinal', 0) + crossed
                    context = dict(triggerMode=mode, interval=interval, latitude=here[0], longitude=here[1], relativeAltitudeM=here[2])
                    if crossed > 1:
                        self.photo(auto['sequence'], f'auto-missed-{ordinal}',
                                   dict(missingCount=crossed-1), '本地遥测跨过多个拍照间隔，未以同一画面补齐')
                    self.photo(auto['sequence'], f'auto-{ordinal}', context, self.gimbal_error)
                    auto['ordinal'] = ordinal
                auto['accumulated'] = accumulated % interval
            self.position = here if active else None
            auto['lastAt'] = item['time']

    def arrive(self, seq, at):
        if not 0 <= seq < len(self.state['waypoints']) or seq in self.state['reached']:
            return
        self.state['reached'].append(seq)
        config = self.state['waypoints'][seq]
        gimbal_error = self.apply_gimbal(seq)
        if config['action'] == 'TAKE_PHOTO':
            self.photo(seq, 'single', error=gimbal_error)
        previous = self.state.get('automatic', {})
        keep = config['mode'] == 'KEEP'
        mode = previous.get('mode', 'STOP') if keep else config['mode']
        if seq == len(self.state['waypoints']) - 1:
            mode = 'STOP'
        self.state['automatic'] = dict(sequence=seq, mode=mode, ordinal=0, accumulated=0,
            interval=previous.get('interval', 0) if keep else config['interval'], lastAt=at)
        p = self.position_frame
        self.position = (p['lat']/1e7, p['lon']/1e7, p.get('relative_alt', 0)/1000) if p else None

    def poll(self):
        with self.lock:
            if self.state['status'] != 'RECORDING':
                return
            events = self.agent.adapter(self.state['deviceNo'], 'events', self.state['cursor'])
            cursor = self.state['cursor']
            if events and (events[-1]['id'] < cursor or events[0]['id'] > cursor + 1):
                self.state['warnings'].append('本地飞控适配器已重启，未重放旧到点事件')
                self.state['cursor'] = events[-1]['id']
                self.state['automatic'] = {}
            else:
                received_at = time.time()*1000
                for item in events:
                    if item['id'] <= cursor:
                        continue
                    # A delayed event must not photograph the current position as an old waypoint.
                    if received_at - item['time'] > 2500:
                        if item.get('name') == 'WAYPOINT_REACHED' and item.get('direction') == 'camera':
                            seq = item.get('payload', {}).get('seq', -1)
                            if 0 <= seq < len(self.state['waypoints']) and self.state['waypoints'][seq]['action'] == 'TAKE_PHOTO':
                                self.photo(seq, 'single', error='本地到点事件已过期，未补拍')
                        self.state['automatic'] = {}
                    else:
                        self.event(item)
                    self.state['cursor'] = item['id']
            if self.camera.error:
                self.state['error'] = self.camera.error
                self.finish(force=True)
            elif self.state.get('finishRequested') and self.can_finish():
                self.finish()
            else:
                self.save()

    def grounded(self):
        return (self.heartbeat is not None and not self.heartbeat.get('base_mode', 0) & 128
                and self.landed == 1 and 0 <= time.time()*1000-self.telemetry_at < 5000)

    def can_finish(self):
        return self.grounded() or (self.mode == 11 and self.loiter_reason == 3
            and 0 <= time.time()*1000-self.telemetry_at < 5000)

    def finish(self, force=False):
        with self.lock:
            if self.state['status'] != 'RECORDING':
                return self.state
            self.state['finishRequested'] = True
            if not force and not self.can_finish():
                self.save()
                return self.state
            if self.camera:
                self.camera.close()
            self.camera = None
            self.state['stoppedAt'] = utc()
            known = {f['filename'] for f in self.state['files']}
            offsets = {}
            for path in sorted(self.directory.glob('segment_*.mp4')):
                if path.name in known:
                    continue
                try:
                    info, dimensions = probe(path)
                    duration = float(info['format']['duration'])
                    if not math.isfinite(duration) or duration <= 0:
                        raise ValueError('视频时长无效')
                    ready = path.with_suffix('.ready.mp4')
                    subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-i', str(path),
                        '-map', '0:v:0', '-c', 'copy', '-movflags', '+faststart', '-y', str(ready)],
                        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
                    os.replace(ready, path)
                    index = int(path.stem.split('_')[1])
                    epoch = next(e for e in reversed(self.state['epochs']) if e['firstIndex'] <= index)
                    offset = offsets.get(epoch['firstIndex'], 0)
                    captured = datetime.fromisoformat(epoch['startedAt']).timestamp() + offset
                    offsets[epoch['firstIndex']] = offset + duration
                    self.state['files'].append(dict(kind='VIDEO', filename=path.name,
                        capturedAt=utc(captured*1000), sizeBytes=path.stat().st_size,
                        durationSeconds=math.ceil(duration), segmentIndex=index, sha256=checksum(path),
                        frameRate=info['streams'][0]['avg_frame_rate'], **dimensions))
                except Exception:
                    self.state['error'] = '机载录像有分段整理失败，原文件保留'
            for seq, config in enumerate(self.state['waypoints']):
                if config['action'] == 'TAKE_PHOTO' and seq not in self.state['reached']:
                    self.photo(seq, 'single', error='本次运行未收到该航点的有效本地到点事件')
            self.state['status'] = 'STOPPED'
            self.save()
            return self.state


class Agent:
    def __init__(self, config, camera_factory=Camera):
        self.config = {**config, 'camera': normalize_camera(config.get('camera'))}
        self.camera_factory = camera_factory
        self.root = Path(config['record_dir']).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.vehicles = {v['device_id']: v for v in config['vehicles']}
        self.adapters = {d: AdapterFeed(config.get('container', 'apexnova-drone-sim'), v['ui_port'])
                         for d, v in self.vehicles.items()}
        if not self.vehicles or any(not re.fullmatch(r'SIM[A-Za-z0-9_-]{1,61}', d) for d in self.vehicles):
            raise ValueError('仅允许配置仿真设备')
        self.sessions, self.lock = {}, threading.RLock()
        for path in self.root.glob('*/manifest.json'):
            state = json.loads(path.read_text(encoding='utf-8'))
            session = Session(self, path.parent, state)
            self.sessions[state['runId']] = session
            if state['status'] in ('PREPARING', 'RECORDING'):
                try:
                    session.resume()
                    session.state['warnings'].append('机载录制服务重启，已保留原分段并继续录像')
                except Exception as error:
                    session.state.update(status='RECORDING', error=str(error))
                    session.finish(force=True)
                session.save()

    def adapter(self, device, endpoint, cursor=None, payload=None):
        return self.adapters[device].request(endpoint, cursor, payload)

    def start(self, device, run, body):
        with self.lock:
            if device not in self.vehicles:
                raise ValueError('未知仿真设备')
            UUID(run)
            count = body.get('waypointCount')
            if type(count) is not int or count < 2:
                raise ValueError('航点数量无效')
            binding = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            if run in self.sessions:
                session = self.sessions[run]
                if session.state['deviceNo'] != device or session.state['binding'] != binding:
                    raise ValueError('本次运行标识已用于其他相机配置')
                return session
            if any(s.state['deviceNo'] == device and s.state['status'] == 'RECORDING' for s in self.sessions.values()):
                raise ValueError('该仿真相机仍在录制其他任务')
            snapshot = self.adapter(device, 'state')
            if snapshot['state']['payload']['armed']:
                raise ValueError('必须在起飞解锁前准备机载录像')
            points = self.adapter(device, 'camera-mission')
            if not isinstance(points, list) or len(points) != count:
                raise ValueError('未读到转换层核对后的 VKFly 航点动作')
            events = self.adapter(device, 'events')
            directory = self.root / run
            directory.mkdir(exist_ok=True)
            state = dict(runId=run, deviceNo=device, binding=binding, waypoints=points, protocol='VKFly',
                         mediaConfig=normalize_camera(self.config['camera']),
                         status='PREPARING', startedAt=utc(), files=[], reached=[], warnings=[],
                         cursor=events[-1]['id'] if events else 0, sawArmed=False)
            session = Session(self, directory, state)
            self.sessions[run] = session  # Failed preparation is also a durable, idempotent result.
            session.save()
            try:
                session.resume()
            except Exception:
                state.update(status='STOPPED', error='仿真机载相机启动失败', stoppedAt=utc())
                session.save()
                raise
            self.sessions[run] = session
            return session

    def get(self, device, run):
        UUID(run)
        session = self.sessions.get(run)
        if session is None or session.state['deviceNo'] != device:
            raise KeyError('录像运行不存在')
        return session


def handler(agent, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, code, value):
            data = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.dispatch()

        def do_POST(self):
            self.dispatch()

        def dispatch(self):
            if not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + token):
                self.respond(401, dict(error='需要机载媒体访问凭证'))
                return
            try:
                match = re.fullmatch(r'/v1/devices/(SIM[A-Za-z0-9_-]{1,61})/runs/([a-f0-9-]{36})(?:/(finish|ack|files/([A-Za-z0-9_.-]+)))?', self.path)
                if not match:
                    raise KeyError('接口不存在')
                device, run, action, filename = match.groups()
                length = int(self.headers.get('Content-Length', 0))
                if not 0 <= length <= 1024*1024:
                    raise ValueError('请求超过限制')
                body = json.loads(self.rfile.read(length)) if length else {}
                session = agent.start(device, run, body) if self.command == 'POST' and action is None else agent.get(device, run)
                with session.lock:
                    if self.command == 'POST' and action == 'finish':
                        session.finish()
                    elif self.command == 'POST' and action == 'ack':
                        if session.state['status'] != 'STOPPED':
                            raise ValueError('录像尚未结束')
                        receipts = body.get('files', [])
                        expected = {f['filename']: f for f in session.state['files'] if not f.get('error')}
                        for receipt in receipts:
                            item = expected.get(receipt.get('filename'))
                            if item is None or item['sha256'] != receipt.get('sha256'):
                                raise ValueError('归档确认校验不一致')
                        for receipt in receipts:
                            expected[receipt['filename']]['acknowledgedAt'] = utc()
                        session.save()
                    elif self.command == 'GET' and filename:
                        item = next((f for f in session.state['files'] if f['filename'] == filename and not f.get('error')), None)
                        if session.state['status'] != 'STOPPED' or item is None:
                            raise KeyError('文件尚未完成')
                        path = session.directory / filename
                        size = path.stat().st_size
                        start, end, status = 0, size-1, 200
                        header = self.headers.get('Range')
                        if header:
                            span = re.fullmatch(r'bytes=(\d+)-(\d*)', header)
                            if not span:
                                self.respond(416, dict(error='分段范围无效'))
                                return
                            start, end = int(span[1]), min(size-1, int(span[2]) if span[2] else size-1)
                            if not 0 <= start <= end < size:
                                self.respond(416, dict(error='分段范围无效'))
                                return
                            status = 206
                        self.send_response(status)
                        self.send_header('Content-Type', 'video/mp4' if item['kind'] == 'VIDEO' else 'image/jpeg')
                        self.send_header('Content-Length', str(end-start+1))
                        self.send_header('Accept-Ranges', 'bytes')
                        self.send_header('ETag', '"'+item['sha256']+'"')
                        if status == 206:
                            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
                        self.end_headers()
                        with path.open('rb') as stream:
                            stream.seek(start)
                            remaining = end-start+1
                            while remaining:
                                chunk = stream.read(min(256*1024, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                        return
                    elif action is not None or self.command not in ('GET', 'POST'):
                        raise KeyError('接口不存在')
                    self.respond(200, session.state)
            except KeyError:
                self.respond(404, dict(error='仿真媒体运行或文件不存在'))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as error:
                self.respond(409, dict(error=str(error)))
    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    token = Path(config['token_file']).read_text().strip()
    if len(token) < 32:
        raise ValueError('媒体访问凭证至少需要32个字符')
    agent = Agent(config)
    stopped = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.set())
    server = ThreadingHTTPServer(('127.0.0.1', config.get('port', 9490)), handler(agent, token))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    while not stopped.wait(.2):
        for session in list(agent.sessions.values()):
            try:
                session.poll()
            except Exception as error:
                # Adapter/network loss does not stop local camera recording.
                print(json.dumps(dict(runId=session.state['runId'], warning=str(error))), flush=True)
    server.shutdown()
    for session in agent.sessions.values():
        if session.camera:
            session.camera.close()
            session.save()  # Remains RECORDING and resumes to a new segment on service restart.
    for adapter in agent.adapters.values():
        adapter.close()


if __name__ == '__main__':
    main()
