"""Optional local wire diagnostics for j14-gpio, independent of telemetry logging."""
import base64
import json
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
import threading
import time


CONFIG = Path('/etc/pcb-j14-debug.json')
DIRECTORY = Path('/var/log/pcb-j14-debug')
DISK_LIMIT = 512 * 1024 * 1024
FILE_LIMIT = 16 * 1024 * 1024
CHUNK_SIZE = 4096
LOG = logging.getLogger(__name__)


class RotatingCapture:
    def __init__(self, directory, disk_limit, file_limit):
        self.directory = directory
        directory.mkdir(mode=0o750, parents=True, exist_ok=True)
        self.disk_limit = disk_limit
        self.file_limit = min(file_limit, disk_limit)
        self.files = {
            path: path.stat().st_size for path in sorted(directory.glob('j14-*.jsonl'))
            if path.stem[4:].isdigit() and path.is_file() and not path.is_symlink()
        }
        self.total = sum(self.files.values())
        self.index = max((int(path.stem[4:]) for path in self.files), default=0)
        self.current = None

    def append(self, event):
        line = (json.dumps(event, separators=(',', ':'), ensure_ascii=True) + '\n').encode('ascii')
        if len(line) > self.file_limit:
            raise OSError('debug record exceeds file limit')
        if self.current is not None and self.files[self.current] + len(line) > self.file_limit:
            self.current = None
        while self.total + len(line) > self.disk_limit:
            oldest = next(iter(self.files))
            oldest.unlink()
            self.total -= self.files.pop(oldest)
            if oldest == self.current:
                self.current = None
        if self.current is None:
            self.index += 1
            path = self.directory / f'j14-{self.index:020d}.jsonl'
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
            os.close(fd)
            self.current = path
            self.files[path] = 0
        with self.current.open('ab', buffering=0) as stream:
            if stream.write(line) != len(line):
                raise OSError('short debug log write')
        self.files[self.current] += len(line)
        self.total += len(line)


class J14DebugCapture:
    def __init__(self, config=CONFIG, directory=DIRECTORY, *, disk_limit=DISK_LIMIT,
                 file_limit=FILE_LIMIT, queue_size=1024, poll_s=0.5):
        self.config = config
        self.directory = directory
        self.disk_limit = disk_limit
        self.file_limit = file_limit
        self.poll_s = poll_s
        self.queue = Queue(maxsize=queue_size)
        self.stop = threading.Event()
        self.enabled = False
        self.dropped = 0  # Only the J14 service thread increments this counter.
        self.writer_dropped = 0
        self.thread = threading.Thread(target=self._run, name='j14-debug', daemon=True)
        self.thread.start()

    def close(self):
        self.enabled = False
        self.stop.set()
        self.thread.join(timeout=1)

    def _enqueue(self, event):
        try:
            self.queue.put_nowait(event)
        except Full:
            self.dropped += 1

    def wire(self, direction, data, monotonic_ns, **fields):
        if not self.enabled or not data:
            return
        timestamp = time.time_ns()
        for offset in range(0, len(data), CHUNK_SIZE):
            self._enqueue(dict(event='wire', direction=direction, time_ns=timestamp,
                               monotonic_ns=monotonic_ns, offset=offset,
                               raw=bytes(data[offset:offset + CHUNK_SIZE]), **fields))

    def event(self, kind, **fields):
        if self.enabled:
            self._enqueue(dict(event=kind, time_ns=time.time_ns(),
                               monotonic_ns=time.monotonic_ns(), **fields))

    def _read_switch(self):
        try:
            with self.config.open('rb') as stream:
                data = stream.read(4097)
            doc = json.loads(data) if len(data) <= 4096 else None
            if isinstance(doc, dict) and type(doc.get('debug_mode')) is bool:
                return doc['debug_mode']
        except (OSError, ValueError):
            pass
        return self.enabled

    def _run(self):
        capture = None
        next_poll = retry_at = 0
        reported_dropped = 0
        while True:
            now = time.monotonic()
            stopping = self.stop.is_set()
            if not stopping and now >= next_poll:
                self.enabled = self._read_switch() and not self.stop.is_set()
                next_poll = now + self.poll_s
            try:
                item = self.queue.get(timeout=0 if stopping else max(0, next_poll - now))
            except Empty:
                if stopping:
                    return
                item = None
            dropped = self.dropped + self.writer_dropped
            if item is None and dropped == reported_dropped:
                continue
            if time.monotonic() < retry_at:
                if item is not None:
                    self.writer_dropped += 1
                continue
            try:
                if capture is None:
                    capture = RotatingCapture(self.directory, self.disk_limit, self.file_limit)
                if dropped != reported_dropped:
                    capture.append(dict(event='dropped', time_ns=time.time_ns(),
                                        count=dropped - reported_dropped, total=dropped))
                    reported_dropped = dropped
                if item is not None:
                    if 'raw' in item:
                        item['raw_b64'] = base64.b64encode(item.pop('raw')).decode('ascii')
                    capture.append(item)
            except OSError as exc:
                if item is not None:
                    self.writer_dropped += 1
                capture = None
                retry_at = time.monotonic() + 5
                LOG.warning('J14 debug log write failed: %s', exc)
