"""One explicitly enabled, ground-only NJ535S/C12 acceptance run."""
import os
import time
from uuid import UUID

from .c12 import C12Camera, device_target
from .j14_commands import matches_reply
from .mission import Mission

KIND = 'MOTOR_PHOTO_TEST'


def preflight(pack, settings):
    run = pack['run_id']
    if not isinstance(run, str) or str(UUID(run)) != run or os.getenv('PCB_MOTOR_PHOTO_RUN') != run:
        raise ValueError('本次电机拍照测试未启用')
    if (settings.flight['mode'] != 'real' or not settings.flight['j14']['enabled']
            or settings.gimbal['mode'] != 'real' or settings.vehicle['device_id'] != 'ANTED1U1CF083F17CFE'):
        raise ValueError('测试要求指定实机、J14 和 C12')
    expected = dict(version=1, kind=KIND, run_id=run, device_id=settings.vehicle['device_id'],
                    issued_at_ms=pack['issued_at_ms'], props_removed=True, throttle_pct=0, duration_s=1,
                    steps=[dict(motor=i, device_yaw_deg=yaw, pitch_down_deg=12)
                           for i, yaw in enumerate((-24, 13, -8, 29), 1)])
    if (pack != expected or pack['props_removed'] is not True or type(pack['issued_at_ms']) is not int
            or any(type(pack[k]) is not int for k in ('version', 'throttle_pct', 'duration_s'))
            or any(type(value) is not int for step in pack['steps'] for value in step.values())):
        raise ValueError('仅允许固定四电机零油门拍照测试包')
    if not -5000 <= time.time_ns() // 1_000_000 - pack['issued_at_ms'] <= 60000:
        raise ValueError('电机测试包超出接收时间窗口')
    config = settings.gimbal['c12']
    targets = {}
    for step in pack['steps']:
        target = dict(yaw_deg=(config['north_offset_deg'] + step['device_yaw_deg']) % 360,
                      pitch_deg=step['pitch_down_deg'])
        device_target(target, config)
        targets[step['motor']] = target
    try:
        C12Camera.check(config)
    except OSError as error:
        raise RuntimeError(f'C12 未就绪：{error}') from error
    return targets


class MotorPhotoTest(Mission):
    def __init__(self, context, deps, telemetry):
        super().__init__(context, deps)
        self.telemetry = telemetry

    def motor_test(self, motor):
        request = dict(command='motor-test', motor=motor, motor_command=209, confirmed=True)
        self.event('MOTOR_INTENT', motor=motor, command=209, throttle_pct=0, duration_s=1)
        reply = self.telemetry.command(request)
        accepted = (reply['ok'] is True and reply.get('wire_request_confirmed') is True
                    and matches_reply(reply, request) and reply.get('result') == 0)
        self.event('MOTOR_ACK', motor=motor, accepted=accepted, reply=reply)
        if not accepted:
            raise RuntimeError(f'电机 {motor} 自检回执未通过')
        time.sleep(1)
        state = self.telemetry.snapshot()
        if not state['connected'] or state['values'].get('armed') is not False:
            raise RuntimeError('自检后飞控心跳或锁定状态异常')

    def photograph(self, motor, target):
        context = dict(motor=motor, point=f'M{motor}')
        deadline = time.monotonic() + self.pose_wait_s
        while time.monotonic() < deadline:
            pose = self.pose(target, context)
            if pose and pose['stable'] and pose.get('feedback'):
                break
            time.sleep(.05)
        else:
            raise RuntimeError(f'电机 {motor} 自检后云台未停稳')
        pending = self.capture(context, pose)
        photo = pending.result(self.camera.confirmation_wait_s)
        self.record_capture(photo, context)
        self.fetch_photos()
        if self.media_failures:
            raise RuntimeError(f'电机 {motor} 对应原图读取失败')

    def execute(self):
        try:
            self.camera = self.cameras.open(self.directory, self.event)
            self.event('ACCEPTED')
            for motor, target in self.singles.items():
                self.motor_test(motor)
                self.photograph(motor, target)
            self.event('SUCCEEDED')
        except Exception as error:
            self.event('FAILED', reason=str(error) or type(error).__name__)
        finally:
            if self.camera:
                self.camera.close()
