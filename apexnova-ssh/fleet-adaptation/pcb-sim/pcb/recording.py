"""Local RTSP recording controlled by the PCB mission lifecycle."""
import csv
import hashlib
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid5
from .media_storage import SpaceLimit


def now():
    return datetime.now(timezone.utc).isoformat()


def available(config):
    return bool(config.get('rtsp_url') and shutil.which('ffmpeg'))


def segments(directory, run_id):
    for attempt in sorted(directory.glob('recording-[0-9]*')):
        index_base = int(attempt.name.split('-')[1]) * 100000
        playlist = attempt / 'segments.csv'
        stamp = attempt / 'started'
        if not playlist.is_file() or not stamp.is_file():
            continue
        started = datetime.fromisoformat(stamp.read_text(encoding='ascii'))
        with playlist.open(encoding='utf-8') as listing:
            for name, begin, end in csv.reader(listing):
                index = int(Path(name).stem.split('_')[1])
                capture = str(uuid5(UUID(run_id), f'video:{index_base + index}'))
                path = directory / (capture + '.mp4')
                if not path.exists() and (attempt / name).is_file():
                    (attempt / name).replace(path)
                if not path.is_file() or not path.stat().st_size:
                    continue
                checksum = hashlib.sha256()
                with path.open('rb') as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        checksum.update(block)
                yield dict(capture_id=capture, segment_index=index_base + index, size_bytes=path.stat().st_size,
                           sha256=checksum.hexdigest(), channel='GimbalCamera',
                           started_at=(started + timedelta(seconds=float(begin))).isoformat(),
                           ended_at=(started + timedelta(seconds=float(end))).isoformat(),
                           duration_s=round(float(end) - float(begin), 3))


class Recording:
    def __init__(self, config, directory, run_id, event, storage=None):
        self.config, self.directory, self.run_id, self.event = config, directory, run_id, event
        self.storage = storage
        self.ready, self.stopping = threading.Event(), threading.Event()
        self.worker = threading.Thread(target=self.run, name='mission-recording', daemon=True)

    def space(self):
        if self.storage:
            try:
                self.storage.check_write('video')
                return True
            except SpaceLimit:
                return False
        return shutil.disk_usage(self.directory).free >= self.config['min_free_mib'] * 1024 * 1024

    def start(self):
        if not available(self.config):
            raise RuntimeError('PCB 录像需要配置本地 RTSP 视频源并安装 FFmpeg')
        if not self.storage and not self.space():
            raise RuntimeError('PCB 本地录像空间不足')
        self.worker.start()
        if not self.ready.wait(self.config['start_wait_s']):
            self.stop()
            raise RuntimeError('PCB 录像在起飞前未能写入有效视频')

    def stop(self):
        self.stopping.set()
        if self.worker.ident is not None:
            self.worker.join()

    def run(self):
        attempt, gap = 0, None
        while not self.stopping.is_set():
            if not self.space():
                if self.storage and not self.ready.is_set():
                    self.event('RECORDING_GAP', reason='PCB 任务媒体配额或分区保留空间不足')
                    self.ready.set()  # Storage exhaustion skips this recording, not the flight.
                    return
                if self.ready.is_set() and gap is None:
                    gap = (now(), 'PCB 本地录像空间不足')
                self.stopping.wait(1)
                continue
            try:
                begin, gap = self.record(attempt, gap)
                if not self.stopping.is_set() and self.ready.is_set() and gap is None:
                    gap = (begin, 'C12 视频流中断')
            except SpaceLimit as error:
                self.event('RECORDING_GAP', reason=str(error))
                self.ready.set()
                return
            except OSError as error:
                if self.ready.is_set() and gap is None:
                    gap = (now(), f'录像文件或进程异常 ({type(error).__name__})')
            attempt += 1
            self.stopping.wait(1)
        try:
            for segment in segments(self.directory, self.run_id):
                self.event('VIDEO', **segment)
        except (OSError, ValueError) as error:
            self.event('RECORDING_GAP', reason=f'录像清单收尾失败 ({type(error).__name__})', ended_at=now())
        if gap:
            self.event('RECORDING_GAP', started_at=gap[0], ended_at=now(), reason=gap[1])
        if self.ready.is_set():
            self.event('RECORDING_STOPPED')

    def record(self, attempt, gap):
        folder = self.directory / f'recording-{attempt:06d}'
        folder.mkdir()
        started, last_frame = now(), now()
        (folder / 'started').write_text(started, encoding='ascii')
        progress = folder / 'progress'
        command = [
            'ffmpeg', '-nostdin', '-v', 'error', '-rtsp_transport', 'tcp', '-timeout', '4000000',
            '-i', self.config['rtsp_url'], '-map', '0:v:0', '-c:v', 'copy',
            '-progress', progress.name, '-stats_period', '0.25', '-f', 'segment',
            '-segment_time', str(self.config['segment_s']), '-reset_timestamps', '1',
            '-segment_list', 'segments.csv', '-segment_list_type', 'csv', 'segment_%06d.mp4',
        ]
        with subprocess.Popen(command, cwd=folder, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            try:
                last_progress, offset = 0, 0
                waiting_since = time.monotonic()
                while process.poll() is None and not self.stopping.wait(.25):
                    if not self.space():
                        if self.storage and not self.ready.is_set():
                            raise SpaceLimit('PCB 任务媒体配额或分区保留空间不足')
                        gap = gap or (last_frame, 'PCB 本地录像空间不足')
                        break
                    if progress.is_file():
                        with progress.open('rb') as report:
                            report.seek(offset)
                            lines = report.read().splitlines(keepends=True)
                        for line in lines:
                            if not line.endswith(b'\n'):
                                break
                            offset += len(line)
                            key, _, value = line.strip().partition(b'=')
                            if key != b'out_time_us' or not value.isdigit() or int(value) <= last_progress:
                                continue
                            waiting_since = time.monotonic()
                            last_progress, last_frame = int(value), now()
                            if gap:
                                self.event('RECORDING_GAP', started_at=gap[0], ended_at=last_frame, reason=gap[1])
                                gap = None
                            if not self.ready.is_set():
                                self.event('RECORDING_STARTED', started_at=started)
                                self.ready.set()
                    if time.monotonic() - waiting_since >= self.config['start_wait_s']:
                        break
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
                    try:
                        process.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        process.kill()
        return last_frame, gap
