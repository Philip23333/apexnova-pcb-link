"""Read Gazebo RGB frames to stdout; stderr is reserved for diagnostics."""
import os
import queue
import signal
import sys
import threading

from gz.transport13 import Node
from gz.msgs10.image_pb2 import Image

width = int(os.environ.get('CAMERA_WIDTH', '640'))
height = int(os.environ.get('CAMERA_HEIGHT', '480'))
topic = os.environ.get('CAMERA_TOPIC', '/simulation/iris/camera/image')
frames = queue.Queue(maxsize=1)
stopped = threading.Event()


def shutdown(*_):
    # Raising also interrupts a blocked stdout write after docker exec detaches.
    raise SystemExit(0)


signal.signal(signal.SIGTERM, shutdown)
signal.signal(signal.SIGINT, shutdown)


def receive(message):
    if (message.width, message.height, message.step, message.pixel_format_type) != (width, height, width * 3, 3):
        # RGB_INT8 is enum 3 in gz.msgs.Image; never feed a different layout to FFmpeg.
        return
    if len(message.data) != width * height * 3:
        return
    try:
        frames.put_nowait(message.data)
    except queue.Full:
        try:
            frames.get_nowait()
        except queue.Empty:
            pass
        try:
            frames.put_nowait(message.data)
        except queue.Full:
            pass


node = Node()
if not node.subscribe(Image, topic, receive):
    raise SystemExit('Cannot subscribe to camera image topic')
try:
    while not stopped.is_set():
        try:
            frame = frames.get(timeout=5)
        except queue.Empty:
            raise SystemExit('No camera frames for five seconds')
        view = memoryview(frame)
        while view:
            view = view[os.write(sys.stdout.fileno(), view):]
except BrokenPipeError:
    pass
