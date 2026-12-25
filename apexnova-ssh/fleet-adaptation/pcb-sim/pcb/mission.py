"""PCB mission validation and execution."""
import json
import math
import time
from collections import deque
from pathlib import Path
from uuid import UUID, uuid5
from dataclasses import dataclass
from typing import Callable

from .camera_port import CameraFactory
from .config_model import defaults

METRES_PER_DEGREE = 111195
REPOSITION_COMMAND = 192
CONDITION_YAW_COMMAND = 115
REVIEW_TRAVEL_FACTOR = 1.2

def number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f'数值须在 {low} 至 {high} 之间')


def validate(pack, device, max_waypoints):
    if type(pack['version']) is not int or pack['version'] not in (1, 2) or pack['device_id'] != device:
        raise ValueError('任务包版本或设备无效')
    if str(UUID(pack['run_id'])) != pack['run_id']:
        raise ValueError('运行 ID 需使用标准 UUID')
    flight, payload = pack['flight'], pack['payload']
    takeoff, points = flight['takeoff'], flight['points']
    number(takeoff['height_m'], 2, 50)
    if takeoff['height_ref'] != 'HOME_RELATIVE' or flight['finish'] not in ('RTL', 'HOLD', 'LAND'):
        raise ValueError('起飞高度基准或结束动作无效')
    if flight.get('failure_finish', 'RTL') not in ('RTL', 'HOLD', 'LAND'):
        raise ValueError('异常收尾无效')
    if not 1 <= len(points) <= max_waypoints:
        raise ValueError(f'航点数量须在 1 至 {max_waypoints} 之间')
    if (payload['yaw_ref'], payload['pitch_convention']) != ('TRUE_NORTH', 'DOWN_POSITIVE'):
        raise ValueError('吊舱参考系无效')
    current = pack['version'] == 2
    if current:
        if flight['finish'] != 'RTL' or flight.get('failure_finish', 'RTL') != 'RTL':
            raise ValueError('新版航线统一使用返航')
        if type(payload['record']) is not bool:
            raise ValueError('任务录像开关无效')
        number(takeoff['pitch_deg'], -90, 90)
    ids = [p['id'] for p in points]
    if any(not isinstance(i, str) or not i or len(i) > 32 for i in ids) or len(set(ids)) != len(ids):
        raise ValueError('点位 ID 无效或重复')
    for point in points:
        if current:
            if point['height_ref'] != 'HOME_RELATIVE':
                raise ValueError('新版航点使用相对 HOME 高度')
            number(point['aircraft_heading_deg'], 0, 359.99)
            number(point['departure_pitch_deg'], -90, 90)
        number(point['lat'], -89.99, 89.99)
        number(point['lon'], -180, 180)
        number(point['speed_mps'], .3, 8)
        number(point.get('hold_s', 0), 0, 32767)
        if point['height_ref'] not in ('HOME_RELATIVE', 'MSL'):
            raise ValueError('点位高度基准无效')
        number(point['height_m'], 2 if point['height_ref'] == 'HOME_RELATIVE' else -400,
               50 if point['height_ref'] == 'HOME_RELATIVE' else 5000)
    singles, segments = {}, {}
    adjacent = dict(zip(zip(ids, ids[1:]), zip(points, points[1:])))
    for action in payload['actions']:
        if action['type'] == 'SINGLE':
            point = action['at']
            if point not in ids or point in singles:
                raise ValueError('单拍点位无效或重复')
            number(action['yaw_deg'], 0, 360)
            number(action['pitch_deg'], -90, 90)
            if 'aircraft_heading_deg' in action:
                number(action['aircraft_heading_deg'], 0, 359.99)
            singles[point] = action
        elif action['type'] in ('DISTANCE', 'TIME'):
            key = (action['from'], action['to'])
            if key not in adjacent or key in segments:
                raise ValueError('定距航段或姿态引用无效')
            if 'pose' in action:
                number(action['pose']['yaw_deg'], 0, 360)
                number(action['pose']['pitch_deg'], -90, 90)
            elif action['pose_from'] != key[0]:
                raise ValueError('定距航段或姿态引用无效')
            if action['type'] == 'TIME':
                number(action['interval_s'], 1, 65535)
            else:
                number(action['interval_m'], .5, 100)
                length = math.hypot(*offset(*adjacent[key]))
                if not 0 < length <= 500 or length / action['interval_m'] > 250:
                    raise ValueError('定距航段长度或拍照数量无效')
            segments[key] = action
        else:
            raise ValueError('吊舱动作类型无效')
    if any('pose' not in action and action['pose_from'] not in singles for action in segments.values()):
        raise ValueError('航段未配置引用的点位姿态')
    return singles, segments


def offset(origin, point):
    lon = (point['lon'] - origin['lon'] + 180) % 360 - 180
    return ((point['lat'] - origin['lat']) * METRES_PER_DEGREE,
            lon * METRES_PER_DEGREE * math.cos(math.radians(origin['lat'])))


def errors(point, position):
    height = position['height_m' if point['height_ref'] == 'HOME_RELATIVE' else 'msl_m']
    return math.hypot(*offset(point, position)), abs(height - point['height_m'])


class Segment:
    def __init__(self, mission, start, end, interval, pose, pose_wait_s=12, capture_wait_s=3,
                 *, window_pct=100, timed=False):
        self.timed = timed
        self.started = None
        self.window_pct = window_pct
        self.mission, self.start, self.end, self.pose = mission, start, end, pose
        self.pose_wait_s, self.capture_wait_s = pose_wait_s, capture_wait_s
        self.action = dict(from_point=start['id'], to_point=end['id'])
        self.interval, self.index = interval, 1
        self.travel_m = 0.0
        self.path = deque(maxlen=40)
        self.pending = None
        self.enabled = True
        self.body_frame = getattr(mission.flight, 'segment_body_yaw', False) is True

    def prepare(self):
        flight = self.mission.flight
        north, east = offset(self.start, self.end)
        heading = math.degrees(math.atan2(east, north)) % 360
        if self.body_frame:
            if not getattr(self.mission.camera, 'uses_body_yaw', False) or 'body_yaw_deg' not in self.pose:
                raise RuntimeError('定距拍照缺少机头相对角或云台能力')
        elif not self.timed:
            flight.require(CONDITION_YAW_COMMAND, heading, 0, 0, 0)

        def ready():
            flight.guided()
            attitude = flight.attitude()
            pose = self.mission.pose(self.pose, self.action)
            if not attitude or not pose or not pose['stable']:
                return False
            if self.body_frame:
                return pose.get('feedback') is True
            if self.timed:
                return True
            return abs((math.degrees(attitude['yaw']) - heading + 180) % 360 - 180) <= 3

        deadline = time.monotonic() + self.pose_wait_s
        while time.monotonic() < deadline:
            self.mission.check_stop()
            flight.poll()
            if ready():
                return
        raise MediaActionError('航段机头或云台未稳定')

    def track(self, position):
        if self.path:
            previous, _ = self.path[-1]
            if position['sample'] == previous['sample']:
                return
            self.travel_m += math.hypot(*offset(previous, position))
        self.path.append((position, self.travel_m))

    def photo_context(self):
        field = 'elapsed_s' if self.timed else 'distance_m'
        return {**self.action, field: self.index * self.interval}

    def advance(self, position):
        if not self.enabled:
            return
        self.track(position)
        self.settle()
        progress = self.travel_m
        if self.timed:
            now = time.monotonic()
            if self.started is None:
                self.started = now
            progress = now - self.started
        reached = int(progress / self.interval)
        while self.index < reached:
            self.mission.event('MISSED', **self.photo_context(), reason='跨过未拍间隔' if self.timed else '累计里程跨过多个未拍间隔')
            self.index += 1
        if (self.window_pct < 100 and self.index == reached
                and progress >= (self.index + self.window_pct / 100) * self.interval):
            self.mission.event('MISSED', **self.photo_context(), reason='超过定时拍照窗口' if self.timed else '超过定距拍照等待里程')
            self.index += 1
            return
        if self.pending is not None:
            return
        if self.body_frame and self.index != reached:
            return  # C12 holds the setpoint. Query fresh feedback at each trigger.
        pose = self.mission.pose(self.pose, self.action)
        if self.index == reached and pose and pose['stable']:
            if self.body_frame:
                if pose.get('feedback') is not True:
                    return
                self.mission.flight.poll(0)
                self.mission.flight.guided()
            context = self.photo_context()
            self.pending = (self.mission.capture(context, pose), context)
            self.index += 1

    def settle(self, wait=False):
        if self.pending is None:
            return
        future, context = self.pending
        if not wait and not future.done():
            return
        if wait and not future.done():
            self.mission.wait_capture(future, self.capture_wait_s)
        try:
            photo = future.result(0)
            position = self.mission.exposure_position(photo)
            actual = next((distance for sample, distance in reversed(self.path) if sample == position), None)
            self.mission.record_capture(photo, dict(context, exposure_position=position, exposure_distance_m=actual))
        except StopRequested:
            raise
        except Exception as error:
            self.mission.event('MISSED', **context, reason=str(error))
        self.pending = None

    def close(self):
        if not self.enabled:
            return
        self.enabled = False
        progress = self.travel_m
        if self.timed:
            progress = time.monotonic() - self.started if self.started is not None else 0
        self.settle(wait=True)
        while self.index <= int(progress / self.interval):
            self.mission.event('MISSED', **self.photo_context(), reason='航段结束时仍未满足拍摄条件')
            self.index += 1


@dataclass(frozen=True)
class MissionDeps:
    arrival: object
    open_flight: Callable
    cameras: CameraFactory
    pose_wait_s: float
    timings: dict
    recording: dict | None = None


@dataclass(frozen=True)
class RunContext:
    pack: dict
    directory: Path
    event: Callable
    singles: dict
    segments: dict
    cancelled: Callable = lambda: False
    media: object = None


class StopRequested(RuntimeError):
    pass


class MediaActionError(RuntimeError):
    pass


class Mission:
    timings = defaults()['mission']

    def __init__(self, context, deps):
        self.pack, self.directory, self.write_event = context.pack, context.directory, context.event
        self.media = context.media
        self.singles, self.segments = context.singles, context.segments
        self.open_flight, self.cameras = deps.open_flight, deps.cameras
        self.pose_wait_s = deps.pose_wait_s
        self.timings = deps.timings
        self.pose_action = None
        self.pose_stable = False
        self.arrival = deps.arrival
        self.flight = self.camera = None
        self.positions = deque(maxlen=80)
        self.confirmed = []
        self.current = self.pack.get('version') == 2
        self.recording_config = getattr(deps, 'recording', None)
        self.cancelled = context.cancelled
        self.handling_failure = False

    def event(self, kind, **details):
        log = getattr(self.flight, 'log', None)
        if log is not None:
            context = {key: details[key] for key in ('point', 'from_point', 'to_point') if key in details}
            action_id = details.get('action_id', details.get('capture_id'))
            if action_id is None and context:
                action_id = str(uuid5(UUID(self.pack['run_id']), json.dumps(context, sort_keys=True)))
                details['action_id'] = action_id
            log.action_id = action_id
            names = {
                'ARRIVED': ('GLOBAL_POSITION_INT', 'GPS_RAW_INT', 'HEARTBEAT'),
                'GIMBAL_SETPOINT': ('ATTITUDE',),
                'GIMBAL_STABLE': ('ATTITUDE',),
                'SHUTTER_INTENT': ('GLOBAL_POSITION_INT', 'ATTITUDE', 'GPS_RAW_INT'),
                'SHUTTER': ('GLOBAL_POSITION_INT', 'ATTITUDE', 'GPS_RAW_INT'),
                'ACK': ('COMMAND_ACK',),
            }.get(kind, ())
            if names:
                details['related_records'] = log.evidence(names, action_id)
        self.write_event(kind, **details)

    def check_stop(self):
        if not getattr(self, 'handling_failure', False) and getattr(self, 'cancelled', lambda: False)():
            raise StopRequested('操作员请求停止任务')

    def sample(self):
        self.check_stop()
        position = self.flight.position()
        if position and (not self.positions or self.positions[-1]['sample'] != position['sample']):
            self.positions.append(position)
        return position

    def exposure_position(self, photo):
        if not self.positions:
            return None
        exposure = self.camera.exposure_time(photo)
        if exposure is None:
            return None
        nearest = min(self.positions, key=lambda p: abs(p['received_at'] - exposure))
        return nearest if abs(nearest['received_at'] - exposure) <= self.timings['exposure_position_max_age_s'] else None

    def pose(self, target, context):
        if self.camera is None:
            raise MediaActionError('相机通道不可用')
        attitude = self.flight.attitude() if self.flight is not None else None
        if self.camera.requires_attitude and not attitude:
            return None
        yaw_key = 'body_yaw_deg' if (getattr(self.camera, 'uses_body_yaw', False)
                                     and 'body_yaw_deg' in target) else 'yaw_deg'
        angles = {axis: target[axis] for axis in (yaw_key, 'pitch_deg')}
        action_id = str(uuid5(UUID(self.pack['run_id']), json.dumps(context, sort_keys=True)))
        if self.pose_action != action_id:
            self.pose_action = action_id
            self.pose_stable = False
            self.event('GIMBAL_SETPOINT', action_id=action_id, target=angles, **context)
        future = self.submit_camera(op='pose', target=angles, attitude=attitude, action_id=action_id)
        pose = self.media_result(future, self.timings['pose_request_wait_s'])
        if pose and pose['stable'] and not self.pose_stable:
            self.pose_stable = True
            self.event('GIMBAL_STABLE', action_id=action_id, target=angles, pose=pose, **context)
        return pose

    @staticmethod
    def media_result(future, timeout=None):
        try:
            return future.result(timeout)
        except Exception as error:
            raise MediaActionError(str(error) or type(error).__name__) from error

    def apply_leg_pose(self, pitch, heading, context):
        target = dict(body_yaw_deg=0, yaw_deg=heading, pitch_deg=pitch)
        deadline = time.monotonic() + self.pose_wait_s
        try:
            while time.monotonic() < deadline:
                self.check_stop()
                self.flight.poll(.05)
                self.flight.guided()
                pose = self.pose(target, context)
                if pose and pose['stable']:
                    return
            raise MediaActionError('航段云台姿态未到位')
        except MediaActionError as error:
            self.event('GIMBAL_FAILED', **context, reason=str(error))

    def capture(self, context, pose):
        capture_id = str(uuid5(UUID(self.pack['run_id']), json.dumps(context, sort_keys=True)))
        event_type = self.camera.shutter_event
        self.event(event_type, capture_id=capture_id, **context, position=self.sample() if self.flight is not None else None)
        return self.submit_camera(op='capture', capture_id=capture_id, pose=pose, context=context)

    def submit_camera(self, **request):
        try:
            return self.camera.executor.submit(self.camera.request, **request)
        except RuntimeError as error:
            raise MediaActionError(str(error)) from error

    def record_capture(self, photo, context):
        if self.camera.deferred_media:
            self.event('MEDIA_PENDING', **context, **photo)
            self.confirmed.append((photo, context))
        else:
            self.event('PHOTO', **context, **photo)

    def fetch_photos(self):
        for photo, context in self.confirmed:
            try:
                future = self.camera.executor.submit(self.camera.fetch, photo)
                while self.flight is not None and not future.done():
                    self.flight.poll(.05)
                self.event('PHOTO', **context, **future.result())
            except Exception as error:
                self.event('MEDIA_FAILED', **context, **photo, reason=str(error) or type(error).__name__)
        self.confirmed.clear()

    def wait_capture(self, pending, seconds):
        deadline = time.monotonic() + seconds
        while not pending.done() and time.monotonic() < deadline:
            self.flight.poll(.05)
            self.flight.guided()
            self.sample()

    def target(self, point, segment, budget=None):
        flight = self.flight
        arrival = self.arrival
        initial = flight.position() or flight.wait(flight.position, self.timings['initial_position_wait_s'], '指点前定位')
        if budget is None:
            horizontal, vertical = errors(point, initial)
            review = max(self.timings['review_min_s'], arrival.stable_s + self.timings['review_stable_margin_s'],
                         (max(horizontal / point['speed_mps'], vertical) + self.timings['review_travel_margin_s'])
                         * REVIEW_TRAVEL_FACTOR)
            budget = dict(deadline=time.monotonic() + max(self.timings['target_min_wait_s'], review * arrival.max_attempts),
                          review=review, attempts=0, fine_adjustments=0)
        sent, stable, stationary, last_sample = None, None, None, None
        next_speed = point['speed_mps']
        ack = None
        while time.monotonic() < budget['deadline']:
            flight.poll(.05)
            flight.guided()
            position = self.sample()
            if not position:
                stable = stationary = None
                continue
            now = time.monotonic()
            horizontal, vertical = errors(point, position)
            if sent is None:
                if budget['attempts'] >= arrival.max_attempts:
                    raise RuntimeError(f'{point["id"]} 指点次数耗尽')
                before = (horizontal, vertical)
                if segment and not budget['attempts']:
                    segment.track(position)
                    if segment.timed:
                        segment.started = time.monotonic()
                if getattr(flight, 'log', None) is not None:
                    flight.log.action_id = str(uuid5(UUID(self.pack['run_id']),
                                                    json.dumps({'point': point['id']}, sort_keys=True)))
                heading_fields = {}
                heading = point.get('aircraft_heading_deg')
                if heading is None and getattr(flight, 'heading_in_reposition', False):
                    heading = self.singles.get(point['id'], {}).get('aircraft_heading_deg')
                if heading is not None:
                    heading_fields['aircraft_heading_deg'] = heading
                flight.reposition(dict(point, **heading_fields) if heading_fields else point, next_speed)
                budget['attempts'] += 1
                sent, ack, stable, stationary = time.monotonic(), (0 if getattr(flight, 'point_recovered', False) else None), None, None
                self.event('REPOSITION', point=point['id'], attempt=budget['attempts'], speed_mps=next_speed, **heading_fields)
                continue
            result = flight.acks.pop(REPOSITION_COMMAND, None)
            if result is not None:
                ack = result
                self.event('ACK', point=point['id'], result=result)
                if result not in (0, 1, 5):
                    raise RuntimeError(f'{point["id"]} 指点被拒绝 ({result})')
            stopped = arrival.stopped(position)
            inner = arrival.within_inner(horizontal, vertical) and stopped
            if segment and not inner:
                try:
                    segment.advance(position)
                except MediaActionError as error:
                    self.event('MISSED', **segment.photo_context(), reason=str(error))
                    segment.index += 1
            if position['sample'] == last_sample:
                continue
            last_sample = position['sample']
            stable = (stable or now) if inner else None
            stationary = (stationary or now) if stopped else None
            if stable is not None and now - stable >= arrival.stable_s:
                self.event('ARRIVED', point=point['id'], horizontal_error_m=horizontal, height_error_m=vertical)
                return budget
            approaching = any(old - new > .15 for old, new in zip(before, (horizontal, vertical)))
            if inner or stationary is None or now - stationary < arrival.stable_s:
                continue
            if ack in (None, 1) and now - sent >= self.timings['reposition_ack_wait_s'] and not approaching:
                self.event('ACK_TIMEOUT', point=point['id'])
                sent = None
            elif now - sent >= budget['review']:
                if arrival.within_outer(horizontal, vertical):
                    if budget['fine_adjustments'] >= arrival.max_fine_adjustments:
                        raise RuntimeError(f'{point["id"]} 微调后仍在到点容差外')
                    budget['fine_adjustments'] += 1
                    next_speed = arrival.fine_speed_mps
                    if segment and segment.enabled:
                        segment.close()
                sent = None
        raise RuntimeError(f'{point["id"]} 到点超时')

    def photo_at(self, point, budget):
        target = self.singles[point['id']]
        deadline = time.monotonic() + self.pose_wait_s
        context = {'point': point['id']}
        if self.camera is None:
            raise MediaActionError('相机通道不可用')
        heading = point.get('aircraft_heading_deg', target.get('aircraft_heading_deg'))
        heading_in_reposition = 'aircraft_heading_deg' in point or getattr(self.flight, 'heading_in_reposition', False)
        heading_sent = False
        heading_stable_since = None
        last_sample = None
        last_sample_at = None
        while time.monotonic() < deadline:
            self.flight.poll()
            self.flight.guided()
            position = self.sample()
            if not position:
                heading_stable_since = None
                continue
            horizontal, vertical = errors(point, position)
            if not (self.arrival.within_inner(horizontal, vertical) and self.arrival.stopped(position)):
                budget = self.target(point, None, budget)
                heading_sent = False
                last_sample = last_sample_at = None
                heading_stable_since = None
                continue
            if heading is not None and not heading_in_reposition and not heading_sent:
                previous = self.flight.attitude()
                last_sample = previous.get('sample') if previous else None
                last_sample_at = None
                self.flight.set_photo_heading(heading)
                self.event('AIRCRAFT_HEADING_SETPOINT', heading_deg=heading, **context)
                heading_sent = True
                continue
            pose = self.pose(target, context)
            if not pose or not pose['stable']:
                heading_stable_since = None
                continue
            if heading is not None:
                attitude = self.flight.attitude()
                rate = attitude.get('yaw_rate') if attitude else None
                yaw = attitude.get('yaw') if attitude else None
                if (type(rate) not in (int, float) or not math.isfinite(rate)
                        or type(yaw) not in (int, float) or not math.isfinite(yaw)
                        or abs(math.degrees(rate)) > 5
                        or abs((math.degrees(yaw) - heading + 180) % 360 - 180) > 3):
                    heading_stable_since = None
                    continue
                now = time.monotonic()
                if last_sample_at is not None and now - last_sample_at >= .5:
                    heading_stable_since = None
                sample = attitude.get('sample')
                if sample is None or sample == last_sample:
                    continue
                last_sample = sample
                last_sample_at = now
                if heading_stable_since is None:
                    heading_stable_since = now
                if now - heading_stable_since < .5:
                    continue
            pending = self.capture(context, pose)
            confirmation_wait_s = self.camera.confirmation_wait_s
            self.wait_capture(pending, confirmation_wait_s)
            if not pending.done():
                raise MediaActionError(f'{point["id"]} 等待成片确认超时（{confirmation_wait_s} 秒）')
            photo = self.media_result(pending)
            self.record_capture(photo, dict(context, exposure_position=self.exposure_position(photo)))
            return
        raise MediaActionError(f'{point["id"]} 云台或机头航向未稳定')

    def execute(self):
        flight_config = self.pack['flight']
        owns_flight = False
        prepared_ground = False
        recording = None
        try:
            self.check_stop()
            self.flight = self.open_flight()
            if self.flight.armed() is not False:
                raise RuntimeError('已有飞行任务或飞控状态未知')
            prepared_ground = True
            try:
                self.camera = self.cameras.open(self.media.directory('photo', self.pack['run_id']) if self.media else self.directory, self.event)
            except (OSError, RuntimeError) as error:
                self.event('CAMERA_FAILED', reason=str(error))
            self.event('ACCEPTED')
            self.check_stop()
            if self.pack['payload'].get('record'):
                from .recording import Recording
                video_dir = self.media.directory('video', self.pack['run_id']) if self.media else self.directory
                recording = Recording(self.recording_config or {}, video_dir, self.pack['run_id'], self.write_event,
                                      storage=self.media)
                recording.start()
                self.check_stop()
            self.event('TAKEOFF')
            owns_flight = True
            self.flight.takeoff(flight_config['takeoff']['height_m'])
            points = flight_config['points']
            if self.current:
                self.apply_leg_pose(flight_config['takeoff']['pitch_deg'],
                                    points[0]['aircraft_heading_deg'], dict(to_point=points[0]['id']))
            prior = None
            for index, point in enumerate(points):
                self.check_stop()
                segment = None
                if prior and (action := self.segments.get((prior['id'], point['id']))):
                    pose = action['pose'] if 'pose' in action else self.singles[action['pose_from']]
                    timed = action['type'] == 'TIME'
                    interval = action['interval_s'] if timed else action['interval_m']
                    if self.camera is None:
                        self.event('MISSED', from_point=prior['id'], to_point=point['id'], reason='相机通道不可用')
                    else:
                        segment = Segment(self, prior, point, interval, pose,
                                          max(self.timings['segment_pose_wait_s'], self.pose_wait_s),
                                          self.camera.confirmation_wait_s,
                                          window_pct=self.timings['segment_window_pct'], timed=timed)
                try:
                    if segment and not self.current:
                        try:
                            segment.prepare()
                        except MediaActionError as error:
                            self.event('MISSED', **segment.action, reason=str(error))
                            segment = None
                    budget = self.target(point, segment)
                except Exception:
                    if segment and segment.pending:
                        segment.pending[0].cancel()
                    raise
                if segment:
                    segment.close()
                if point['id'] in self.singles:
                    try:
                        self.photo_at(point, budget)
                    except MediaActionError as error:
                        self.event('MISSED', point=point['id'], reason=str(error))
                if self.current:
                    following = points[index + 1] if index + 1 < len(points) else None
                    context = dict(from_point=point['id'], to_point=following['id'] if following else 'RTL')
                    self.apply_leg_pose(point['departure_pitch_deg'],
                                        (following or point)['aircraft_heading_deg'], context)
                until = time.monotonic() + point.get('hold_s', 0)
                while time.monotonic() < until:
                    self.check_stop()
                    self.flight.poll(.05)
                    self.flight.guided()
                prior = point
            self.event('FINISHING', action=flight_config['finish'])
            result = self.flight.finish(flight_config['finish'])
            if recording:
                recording.stop()
            if self.confirmed:
                self.fetch_photos()
            self.event('SUCCEEDED', flight_result=result)
        except Exception as error:
            self.handling_failure = True
            result = self.flight.mode() if self.flight else None
            self.event('FAILURE', reason=str(error), mode=result)
            abort = getattr(self.flight, 'abort', None)
            if owns_flight and (abort or (self.flight.mode() in ('GUIDED', 'GUIDE') and self.flight.armed()
                                        and not getattr(self.flight, 'command_uncertain', False))):
                try:
                    if abort:
                        self.event('FINISHING', action='RTL', recovery=True)
                    result = abort() if abort else self.flight.finish(flight_config.get('failure_finish', 'RTL'))
                except Exception as finish_error:
                    result = 'RECOVERY_UNCONFIRMED' if abort else result
                    self.event('FINISH_FAILED', reason=str(finish_error), flight_result=result)
            if recording:
                recording.stop()
            if self.confirmed:
                self.fetch_photos()
            flight_finished = (not owns_flight and prepared_ground) or result == 'GROUND_LOCKED' or str(result).endswith('_LANDED')
            self.event('FAILED', reason=str(error), flight_result=result, flight_finished=flight_finished,
                       stop_confirmed=isinstance(error, StopRequested) and flight_finished)
        finally:
            if self.camera:
                self.camera.close()
            if self.flight:
                self.flight.close()
