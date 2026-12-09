"""Asynchronous PCB log sampling, disk outbox and batch upload."""
import base64
import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

LOG = logging.getLogger(__name__)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class PcbLog:
    def __init__(self, device, directory, config):
        self.device, self.directory, self.config = device, Path(directory), config
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for partial in self.directory.glob('*.tmp'):
            partial.unlink()
        self.session = str(uuid4())
        self.started = time.monotonic()
        self.sequence = 0
        self.items = deque()
        self.windows = {}
        self.condition = threading.Condition()
        self.disk_lock = threading.Lock()
        self.in_flight = None
        self.dropped = 0
        self.stopping = False
        self.writer = threading.Thread(target=self.write_loop, daemon=True)
        self.writer.start()
        if config['upload_url']:
            self.http = build_opener(NoRedirect())
            self.credential = Path(config['device_token_file']).read_text(encoding='utf-8').strip()
            if not self.credential:
                raise ValueError('PCB 日志设备令牌为空')
            threading.Thread(target=self.upload_loop, daemon=True).start()

    def record(self, source, kind, direction, data, *, execution_id=None, action_id=None, event_id=None,
               raw=None, group=None):
        row = dict(utc_time=utc_now(), monotonic_time=int((time.monotonic() - self.started) * 1000),
                   clock_status=self.config['clock_status'], source=source, kind=kind,
                   direction=direction, data=data)
        for key, value in (('execution_id', execution_id), ('action_id', action_id), ('run_event_id', event_id)):
            if value is not None:
                row[key] = value
        if raw:
            row['raw_b64'] = base64.b64encode(raw).decode('ascii')
        with self.condition:
            limit = self.config['queue_limit']
            if len(self.items) >= limit:
                if group is None:
                    for index, (_, candidate) in enumerate(self.items):
                        if candidate is not None:
                            del self.items[index]
                            break
                    else:
                        self.dropped += 1
                        return
                else:
                    self.dropped += 1
                    return
                self.dropped += 1
            self.items.append((row, group))
            self.condition.notify()

    def close(self):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()
        self.writer.join()

    def write_loop(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.items or self.stopping, timeout=.2)
                items, self.items = self.items, deque()
                dropped, self.dropped = self.dropped, 0
                stopping = self.stopping
            ready = []
            for row, group in items:
                if group is None:
                    ready.append(row)
                    continue
                width = self.config['window_ms']
                tick = row['monotonic_time'] // width * width
                key = (group, row.get('execution_id'), tick)
                count = self.windows[key][1] if key in self.windows else 0
                self.windows[key] = (row, count + 1)
            now = int((time.monotonic() - self.started) * 1000)
            for key, (row, count) in tuple(self.windows.items()):
                start = key[2]
                end = start + self.config['window_ms']
                if stopping or end <= now:
                    row['data'] = dict(row['data'], window_start_ms=start, window_end_ms=end, count=count)
                    ready.append(row)
                    del self.windows[key]
            if dropped:
                ready.append(self.diagnostic(now, dropped, 'memory_queue_full'))
            try:
                self.persist(ready)
            except OSError:
                LOG.exception('PCB 日志落盘失败')
                with self.condition:
                    self.dropped += len(ready)
            if stopping:
                return

    def diagnostic(self, tick, count, reason, **details):
        return dict(utc_time=utc_now(), monotonic_time=tick, clock_status=self.config['clock_status'],
                    source='pcb', kind='LOG_DROPPED', direction='LOCAL',
                    data=dict(count=count, reason=reason, **details))

    def persist(self, rows):
        if not rows:
            return
        with self.disk_lock:
            for sample in (False, True):
                subset = [row for row in rows if (row['kind'] in {'TELEMETRY', 'DIAGNOSTIC'}) == sample]
                for index in range(0, len(subset), self.config['batch_size']):
                    self.write_batch(subset[index:index + self.config['batch_size']], sample)
            all_batches = sorted(self.directory.glob('*.json'))
            total = sum(path.stat().st_size for path in all_batches)
            discarded = []
            for path in all_batches:
                if total <= self.config['max_spool_bytes']:
                    break
                if path.name.split('-', 2)[1] != '1' or path == self.in_flight:
                    continue
                payload = json.loads(path.read_bytes())
                discarded.append(dict(session_id=payload['session_id'], first_seq=payload['records'][0]['seq'],
                                      last_seq=payload['records'][-1]['seq'], count=len(payload['records']),
                                      first_time=payload['records'][0]['utc_time'], last_time=payload['records'][-1]['utc_time']))
                total -= path.stat().st_size
                path.unlink()
            for index in range(0, len(discarded), self.config['batch_size']):
                self.write_batch([self.diagnostic(int((time.monotonic() - self.started) * 1000),
                                                 item.pop('count'), 'spool_telemetry_limit', **item)
                                  for item in discarded[index:index + self.config['batch_size']]], False)

    def write_batch(self, rows, sample):
        batch_id = str(uuid4())
        for row in rows:
            self.sequence += 1
            row['seq'] = self.sequence
        batch = dict(schema_version=1, batch_id=batch_id, device_id=self.device, session_id=self.session, records=rows)
        path = self.directory / f'{time.time_ns() // 1_000_000:013d}-{int(sample)}-{batch_id}.json'
        temporary = path.with_suffix('.tmp')
        with temporary.open('wb') as output:
            output.write(json.dumps(batch, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode())
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)

    def upload_once(self):
        with self.disk_lock:
            path = min(self.directory.glob('*.json'), default=None)
            if path is None:
                return False
            self.in_flight = path
        try:
            body = path.read_bytes()
            batch = json.loads(body)
            request = Request(self.config['upload_url'], data=body, headers={
                'Content-Type': 'application/json', 'X-Device-Id': self.config['auth_device_id'],
                'X-Device-Token': self.credential,
            })
            try:
                with self.http.open(request, timeout=self.config['upload_timeout_s']) as response:
                    ack = json.loads(response.read(8192))
            except HTTPError as error:
                if error.code not in (400, 409, 413, 422):
                    raise
                with self.disk_lock:
                    path.replace(path.with_suffix('.rejected'))
                    row = self.diagnostic(int((time.monotonic() - self.started) * 1000), len(batch['records']),
                                          'upload_rejected', status=error.code, batch_id=batch['batch_id'],
                                          session_id=batch['session_id'], first_seq=batch['records'][0]['seq'],
                                          last_seq=batch['records'][-1]['seq'])
                    if not all(record['kind'] == 'LOG_DROPPED' for record in batch['records']):
                        self.write_batch([row], False)
                LOG.error('PCB 日志批次 %s 被天枢拒收，HTTP %d', batch['batch_id'], error.code)
                return True
            expected = {key: batch[key] for key in ('batch_id', 'device_id', 'session_id')}
            if any(ack.get(key) != value for key, value in expected.items()) or ack.get('accepted_count') != len(batch['records']):
                raise RuntimeError('天枢 PCB 日志批次确认不匹配')
            with self.disk_lock:
                path.unlink()
            return True
        finally:
            with self.disk_lock:
                self.in_flight = None

    def upload_loop(self):
        backoff = 1
        while not self.stopping:
            try:
                if not self.upload_once():
                    time.sleep(1)
                backoff = 1
            except (OSError, ValueError, RuntimeError) as error:
                LOG.warning('PCB 日志待补传：%s', error)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
