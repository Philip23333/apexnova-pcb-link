"""Asynchronous PCB log sampling, disk outbox and batch upload."""
import base64
import heapq
import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .log_sampling import WindowSampler
from .log_upload import BatchUploader
from .observer_sink import ObserverSink

from .config_model import LOG_DEFAULTS

LOG = logging.getLogger(__name__)
def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class PcbLog:
    def __init__(self, device, directory, config, *, sinks=None, upload=None):
        self.device, self.directory, self.config = device, Path(directory), config
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for partial in self.directory.glob('*.tmp'):
            partial.unlink()
        self.session = str(uuid4())
        self.started = time.monotonic()
        self.sequence = 0
        self.items = deque()
        self.sampler = WindowSampler(config['window_ms'], config.get('message_windows_ms'))
        self.condition = threading.Condition()
        self.disk_lock = threading.Lock()
        self.in_flight = None
        self.batches = {}
        self.pending_batches = []
        self.sample_batches = []
        self.status_batches = []
        self.spool_bytes = 0
        for path in self.directory.glob('*.json'):
            self.index_batch(path)
        self.rejected_bytes = sum(path.stat().st_size for path in self.directory.glob('*.rejected'))
        self.last_status = self.started
        self.sinks = [ObserverSink(self.directory, config.get('observer_max_bytes', LOG_DEFAULTS['observer_max_bytes']))] if sinks is None else list(sinks)
        self.dropped = 0
        self.drop_details = {}
        self.stopping = False
        self.task_active = lambda: False
        if config.get('log_socket') and not upload:
            from functools import partial
            from .log_bridge import exchange
            upload = partial(exchange, config['log_socket'],
                             timeout=config.get('bridge_ack_timeout_s', LOG_DEFAULTS['bridge_ack_timeout_s']))
        self.uploader = BatchUploader(self, upload)
        if not upload and config['upload_url']:
            self.uploader.credential = Path(config['device_token_file']).read_text(encoding='utf-8').strip()
            if not self.uploader.credential:
                raise ValueError('PCB 日志设备令牌为空')
        self.writer = threading.Thread(target=self.write_loop, daemon=True)
        self.writer.start()
        if upload or config['upload_url']:
            self.uploader.start()

    def record(self, source, kind, direction, data, *, execution_id=None, action_id=None, event_id=None,
               raw=None, group=None, related_records=None, timestamp=None):
        row = dict(utc_time=utc_now(), monotonic_time=int((time.monotonic() - self.started) * 1000),
                   clock_status=self.config['clock_status'], source=source, kind=kind,
                   direction=direction, data=dict(data))
        if timestamp is not None:
            row.update(timestamp)
        if related_records:
            row['related_records'] = list(related_records)
        for key, value in (('execution_id', execution_id), ('action_id', action_id), ('run_event_id', event_id)):
            if value is not None:
                row[key] = value
        if raw:
            row['raw_b64'] = base64.b64encode(raw).decode('ascii')
        if kind == 'DIAGNOSTIC' and self.spool_bytes + self.rejected_bytes >= self.config['max_spool_bytes'] * .8:
            if row.pop('raw_b64', None) is not None:
                row['data']['raw_samples_omitted'] = 1
        reference = dict(device_id=self.device, session_id=self.session)
        row['_reference'] = reference
        with self.condition:
            limit = self.config['queue_limit']
            if len(self.items) >= limit:
                if group is None:
                    for index, (discarded, candidate) in enumerate(self.items):
                        if candidate is not None:
                            del self.items[index]
                            self.remember_drop(discarded, 'memory_queue_full')
                            break
                    else:
                        self.remember_drop(row, 'memory_queue_full')
                        return
                else:
                    self.remember_drop(row, 'memory_queue_full')
                    return
            self.items.append((row, group))
            self.condition.notify()
        return reference

    def remember_drop(self, row, reason):
        self.dropped += 1
        key = (reason, row['source'], row['kind'], row['direction'])
        detail = self.drop_details.setdefault(key, dict(count=0, reason=reason, source=row['source'],
            kind=row['kind'], direction=row['direction'], first_time=row['utc_time'],
            last_time=row['utc_time'], first_monotonic_ms=row['monotonic_time'],
            last_monotonic_ms=row['monotonic_time']))
        detail['count'] += 1
        detail['first_time'] = min(detail['first_time'], row['utc_time'])
        detail['last_time'] = max(detail['last_time'], row['utc_time'])
        detail['first_monotonic_ms'] = min(detail['first_monotonic_ms'], row['monotonic_time'])
        detail['last_monotonic_ms'] = max(detail['last_monotonic_ms'], row['monotonic_time'])

    def close(self):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()
        self.writer.join()
        self.uploader.close()

    def write_loop(self):
        pending = []
        samples = []
        next_flush = 0
        interval = self.config.get('writer_interval_ms', LOG_DEFAULTS['writer_interval_ms']) / 1000
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.stopping, timeout=interval)
                items, drops = (), {}
                if not pending:
                    items, self.items = self.items, deque()
                    drops, self.drop_details = self.drop_details, {}
                    self.dropped = 0
                stopping = self.stopping
            now = int((time.monotonic() - self.started) * 1000)
            idle_width = None if self.task_active() else self.config.get('idle_window_ms')
            ready = list(pending)
            self.sampler.width = self.config['window_ms']
            for row in self.sampler.collect(items, now, stopping, idle_width):
                if row['kind'] in {'TELEMETRY', 'DIAGNOSTIC'} and not row.get('action_id') and not row.get('related_records'):
                    if not samples:
                        next_flush = now + self.config.get('flush_ms', 0)
                    samples.append(row)
                else:
                    ready.append(row)
            if stopping or now >= next_flush or len(samples) >= self.config['batch_size']:
                ready.extend(samples)
                samples.clear()
            for details in drops.values():
                ready.append(self.diagnostic(now, **details))
            if not pending and not stopping and time.monotonic() - self.last_status >= self.config.get('status_interval_s', LOG_DEFAULTS['status_interval_s']):
                ready.append(self.status_record(now))
                self.last_status = time.monotonic()
            try:
                self.persist(ready)
                pending = []
            except OSError:
                LOG.exception('PCB 日志落盘失败')
                pending = [row for row in ready if 'seq' not in row]
            committed = [row for row in ready if 'seq' in row]
            for sink in self.sinks:
                try:
                    sink.write(committed)
                except Exception:
                    LOG.exception('PCB 观测输出失败')
            if stopping and not pending and not self.items and not self.drop_details:
                return
            if pending:
                time.sleep(.2)

    def diagnostic(self, tick, count, reason, **details):
        return dict(utc_time=utc_now(), monotonic_time=tick, clock_status=self.config['clock_status'],
                    source='pcb', kind='LOG_DROPPED', direction='LOCAL',
                    data=dict(count=count, reason=reason, **details))

    def index_batch(self, path):
        size = path.stat().st_size
        self.batches[path] = size
        self.spool_bytes += size
        heapq.heappush(self.pending_batches, path)
        if path.name.split('-', 2)[1] == '1':
            heapq.heappush(self.sample_batches, path)
        if path.name.split('-', 2)[1] == '2':
            heapq.heappush(self.status_batches, path)

    def forget_batch(self, path):
        self.spool_bytes -= self.batches.pop(path)
        for heap in (self.pending_batches, self.sample_batches, self.status_batches):
            while heap and heap[0] not in self.batches:
                heapq.heappop(heap)

    def next_batch(self):
        while self.status_batches and self.status_batches[0] not in self.batches:
            heapq.heappop(self.status_batches)
        if self.status_batches:
            return self.status_batches[0]
        while self.pending_batches and self.pending_batches[0] not in self.batches:
            heapq.heappop(self.pending_batches)
        return self.pending_batches[0] if self.pending_batches else None

    def status_record(self, tick):
        with self.disk_lock:
            paths = [path for path in self.batches if path.name.split('-', 2)[1] != '2']
            boundaries = []
            for path in {min(paths), max(paths)} if paths else ():
                batch = json.loads(path.read_bytes())
                boundaries.extend(dict(session_id=batch['session_id'], seq=row['seq'], utc_time=row['utc_time'])
                                  for row in batch['records'])
            times = [row['utc_time'] for row in boundaries]
            data = dict(producer=str(self.directory.resolve()), pending_batches=len(paths),
                        pending_bytes=self.spool_bytes, rejected_bytes=self.rejected_bytes,
                        first_time=min(times) if times else None, last_time=max(times) if times else None,
                        boundaries=boundaries, max_spool_bytes=self.config['max_spool_bytes'])
        row = dict(utc_time=utc_now(), monotonic_time=tick, clock_status=self.config['clock_status'],
                    source='pcb', kind='LOG_STATUS', direction='LOCAL', data=data)
        temporary = self.directory / 'status.tmp'
        temporary.write_text(json.dumps(row, ensure_ascii=False), encoding='utf-8')
        temporary.replace(self.directory / 'status.snapshot')
        return row

    def persist(self, rows):
        if not rows:
            return
        with self.disk_lock:
            statuses = [row for row in rows if row['kind'] == 'LOG_STATUS' and 'seq' not in row]
            if statuses:
                self.write_batch(statuses, 2)
            for sample in (False, True):
                subset = [row for row in rows if row['kind'] != 'LOG_STATUS' and 'seq' not in row and
                          (row['kind'] in {'TELEMETRY', 'DIAGNOSTIC'} and
                           not row.get('action_id') and not row.get('related_records')) == sample]
                for index in range(0, len(subset), self.config['batch_size']):
                    self.write_batch(subset[index:index + self.config['batch_size']], sample)
            protected = []
            while self.sample_batches and self.spool_bytes + self.rejected_bytes > self.config['max_spool_bytes']:
                path = heapq.heappop(self.sample_batches)
                if path not in self.batches:
                    continue
                if path == self.in_flight or (isinstance(self.in_flight, set) and path in self.in_flight):
                    protected.append(path)
                    continue
                payload = json.loads(path.read_bytes())
                records = payload['records']
                if any(row['kind'] not in {'TELEMETRY', 'DIAGNOSTIC'} or row.get('action_id')
                       or row.get('related_records') for row in records):
                    continue
                detail = dict(session_id=payload['session_id'], first_seq=min(row['seq'] for row in records),
                              last_seq=max(row['seq'] for row in records), count=len(records),
                              first_time=min(row['utc_time'] for row in records),
                              last_time=max(row['utc_time'] for row in records))
                # Persist the missing-range report before removing its source batch.
                self.write_batch([self.diagnostic(int((time.monotonic() - self.started) * 1000),
                                  detail.pop('count'), 'spool_telemetry_limit', **detail)], False)
                path.unlink()
                self.forget_batch(path)
            for path in protected:
                heapq.heappush(self.sample_batches, path)

    def write_batch(self, rows, sample):
        batch_id = str(uuid4())
        first_sequence = self.sequence
        for row in rows:
            self.sequence += 1
            row['seq'] = self.sequence
            reference = row.get('_reference')
            if reference is not None:
                reference['seq'] = self.sequence
        records = [{key: value for key, value in row.items() if key != '_reference'} for row in rows]
        batch = dict(schema_version=1, batch_id=batch_id, device_id=self.device, session_id=self.session, records=records)
        path = self.directory / f'{time.time_ns() // 1_000_000:013d}-{int(sample)}-{batch_id}.json'
        temporary = path.with_suffix('.tmp')
        try:
            with temporary.open('wb') as output:
                output.write(json.dumps(batch, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode())
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(path)
        except OSError:
            self.sequence = first_sequence
            for row in rows:
                row.pop('seq', None)
                if '_reference' in row:
                    row['_reference'].pop('seq', None)
            raise
        for row in rows:
            row.pop('_reference', None)
        self.index_batch(path)
        self.uploader.wake.set()

    def upload_once(self):
        return self.uploader.upload_once()
