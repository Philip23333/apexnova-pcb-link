"""Camera contract and adapter factory for execution and media recovery."""
from concurrent.futures import ThreadPoolExecutor
from typing import Protocol


class CameraPort(Protocol):
    executor: ThreadPoolExecutor
    confirmation_wait_s: float
    deferred_media: bool
    shutter_event: str
    requires_attitude: bool

    def request(self, *, op, **details): ...
    def exposure_time(self, photo): ...
    def fetch(self, photo): ...
    def close(self): ...


class CameraFactory(Protocol):
    def open(self, directory, event) -> CameraPort: ...
    def recover(self, directory, photo): ...


class ConfiguredCameraFactory:
    def __init__(self, settings):
        self.settings = settings
        self.write_guard = None

    def open(self, directory, event):
        if self.settings['mode'] == 'real':
            from .c12 import C12Camera
            return C12Camera({**self.settings['c12'], 'write_guard': self.write_guard}, directory, event)
        from .camera_simulation import CameraLink
        return CameraLink(self.settings, directory)

    def recover(self, directory, photo):
        if self.settings['mode'] != 'real':
            raise RuntimeError('当前服务配置没有 C12 原图通道')
        from .c12 import C12Camera
        return C12Camera.fetch_photo({**self.settings['c12'], 'write_guard': self.write_guard}, directory, photo)
