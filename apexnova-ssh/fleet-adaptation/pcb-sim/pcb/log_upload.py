"""Exact-batch upload and acknowledgement, independent from log sampling."""
import heapq
import json
import http.client
import logging
import threading
import time
from contextlib import contextmanager
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from .config_model import LOG_DEFAULTS

LOG = logging.getLogger(__name__)


class BatchHttp:
    def __init__(self):
        self.connection = None
        self.address = None

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    @contextmanager
    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        address = (url.scheme, url.hostname, url.port, timeout)
        if self.connection is None or self.address != address:
            self.close()
            connection = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
            self.connection = connection(url.hostname, url.port, timeout=timeout)
            self.address = address
        try:
            self.connection.request('POST', url.path + ('?' + url.query if url.query else ''),
                                    body=request.data, headers=dict(request.header_items()))
            response = self.connection.getresponse()
            if response.status >= 300:
                raise HTTPError(request.full_url, response.status, response.reason, response.headers, None)
            yield response
            if not response.isclosed():
                self.close()
            response.close()
        except http.client.HTTPException as error:
            self.close()
            raise OSError(str(error)) from error
        except Exception:
            self.close()
            raise


class BatchUploader:
    def __init__(self, outbox, upload=None):
        self.upload = upload
        self.outbox, self.config = outbox, outbox.config
        self.http = BatchHttp()
        self.credential = ''
        self.wake = threading.Event()
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.upload_loop, daemon=True)
        self.thread.start()

    def close(self):
        self.wake.set()
        if self.thread:
            self.thread.join()
        self.http.close()

    def upload_group(self, first):
        outbox = self.outbox
        with outbox.disk_lock:
            paths = [first]
            batches = [json.loads(first.read_bytes())]
            size = outbox.batches[first]
            limit = self.config.get('group_max_batches', LOG_DEFAULTS['group_max_batches'])
            budget = self.config.get('group_max_bytes', LOG_DEFAULTS['group_max_bytes'])
            candidates = heapq.nsmallest(limit * 2, outbox.batches)
            if outbox.status_batches:
                candidates = heapq.nsmallest(limit, outbox.status_batches) + candidates
            for path in candidates:
                if path in paths or path not in outbox.batches:
                    continue
                if size + outbox.batches[path] > budget or len(paths) >= limit:
                    break
                batch = json.loads(path.read_bytes())
                if batch['session_id'] != batches[0]['session_id']:
                    continue
                size += outbox.batches[path]
                paths.append(path)
                batches.append(batch)
            outbox.in_flight = set(paths)
        receipts = self.upload(batches)
        if len(receipts) != len(batches):
            raise RuntimeError('PCB 补传确认数量不匹配')
        for batch, ack in zip(batches, receipts):
            self.check_ack(batch, ack)
        with outbox.disk_lock:
            for path in paths:
                path.unlink()
                outbox.forget_batch(path)
        return True

    @staticmethod
    def check_ack(batch, ack):
        expected = {key: batch[key] for key in ('batch_id', 'device_id', 'session_id')}
        if any(ack.get(key) != value for key, value in expected.items()) or ack.get('accepted_count') != len(batch['records']):
            raise RuntimeError('天枢 PCB 日志批次确认不匹配')

    def upload_once(self):
        outbox = self.outbox
        with outbox.disk_lock:
            if outbox.in_flight is not None:
                return False
            path = outbox.next_batch()
            if path is None:
                return False
            outbox.in_flight = path
        try:
            if self.upload:
                return self.upload_group(path)
            body = path.read_bytes()
            batch = json.loads(body)
            try:
                request = Request(self.config['upload_url'], data=body, headers={
                    'Content-Type': 'application/json', 'X-Device-Id': self.config['auth_device_id'],
                    'X-Device-Token': self.credential,
                })
                with self.http.open(request, timeout=self.config['upload_timeout_s']) as response:
                    ack = json.loads(response.read(8192))
            except HTTPError as error:
                if error.code not in (400, 409, 413, 422):
                    raise
                with outbox.disk_lock:
                    path.replace(path.with_suffix('.rejected'))
                    outbox.rejected_bytes += outbox.batches[path]
                    outbox.forget_batch(path)
                    row = outbox.diagnostic(int((time.monotonic() - outbox.started) * 1000), len(batch['records']),
                                          'upload_rejected', status=error.code, batch_id=batch['batch_id'],
                                          session_id=batch['session_id'], first_seq=batch['records'][0]['seq'],
                                          last_seq=batch['records'][-1]['seq'])
                    if not all(record['kind'] == 'LOG_DROPPED' for record in batch['records']):
                        outbox.write_batch([row], False)
                LOG.error('PCB 日志批次 %s 被天枢拒收，HTTP %d', batch['batch_id'], error.code)
                return True
            self.check_ack(batch, ack)
            with outbox.disk_lock:
                path.unlink()
                outbox.forget_batch(path)
            return True
        finally:
            with outbox.disk_lock:
                outbox.in_flight = None

    def upload_loop(self):
        backoff = self.config.get('upload_retry_min_s', LOG_DEFAULTS['upload_retry_min_s'])
        while not self.outbox.stopping:
            try:
                self.wake.clear()
                if not self.upload_once():
                    self.wake.wait(self.config.get('upload_retry_min_s', LOG_DEFAULTS['upload_retry_min_s']))
                backoff = self.config.get('upload_retry_min_s', LOG_DEFAULTS['upload_retry_min_s'])
            except (OSError, ValueError, RuntimeError) as error:
                LOG.warning('PCB 日志待补传：%s', error)
                # New records must not bypass retry backoff during a link failure.
                with self.outbox.condition:
                    self.outbox.condition.wait_for(lambda: self.outbox.stopping, timeout=backoff)
                backoff = min(backoff * 2, self.config.get('upload_retry_max_s', LOG_DEFAULTS['upload_retry_max_s']))
