"""Versioned hot updates to the scheduler's module files."""
import copy
import hashlib
import json
import logging
import math
import sys
import os
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from . import config_model as model
from .config_fields import (GROUPS, LOCAL_STREAM, MISSING, MODULE_PREFIX, display_value, field_spec, module_template,
                            note_fields)
from .configuration import load_service

LOG = logging.getLogger(__name__)
LIMIT = 64


class ConfigConflict(Exception):
    pass


def load_modules(profile):
    return {name: file.read_bytes() for name in model.SPLIT_FILES if (file := profile.with_name(name)).is_file()}


def decode(modules):
    return {name: json.loads(raw.decode('utf-8-sig')) for name, raw in modules.items()}


def encode(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode()


def revision(modules):
    return hashlib.sha256(encode({name: hashlib.sha256(raw).hexdigest()
                                  for name, raw in sorted(modules.items())})).hexdigest()


def atomic_write(path, data):
    with NamedTemporaryFile(dir=path.parent, prefix='.pcb-config-', delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def update_field(doc, key, value):
    *parents, leaf = key.split('.')
    for name in parents:
        if value is None and name not in doc:
            return
        doc = doc.setdefault(name, {})
    if value is None:
        doc.pop(leaf, None)
        doc.pop('_说明_' + leaf, None)
    else:
        doc[leaf] = value


def check_stream(url):
    if url == '':
        return
    if not isinstance(url, str) or len(url) > 200 or not LOCAL_STREAM.fullmatch(url):
        raise ValueError('录像源须为本机 MediaMTX 地址 rtsp://127.0.0.1:8554/流名称，或留空停用')
    try:
        probe = subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'rtsp,tcp',
                                '-rtsp_transport', 'tcp', '-select_streams', 'v:0', '-show_entries',
                                'stream=codec_name', '-of', 'csv=p=0', url],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError('板端取流测试超时，或缺少 ffprobe') from error
    if probe.returncode or not probe.stdout.strip():
        raise ValueError('板端没有从此地址读到视频')


class DashboardConfig:
    def __init__(self, args, registry, modules):
        self.args, self.registry = args, registry
        self.profile = args.config.resolve()
        self.modules = modules
        self.version = revision(modules)
        self.history_path = self.profile.with_name('.dashboard-config-history.json')

    @contextmanager
    def locked(self):
        # Same lock as the existing local diagnostic editor. Registry.start uses the second lock.
        if os.name != 'posix':
            with self.registry.lock:
                yield
            return
        import fcntl
        with self.profile.with_suffix('.dashboard.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.registry.lock:
                yield

    def history(self):
        try:
            return json.loads(self.history_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return []

    def outcome(self, op):
        if 'state' in op:
            return op['state']
        return 'APPLIED' if op['after'] == self.version else 'FAILED'

    @staticmethod
    def result(op, state):
        return {key: op[key] for key in ('id', 'module', 'diff', 'at', 'after')} | {
            'state': state, 'success': state == 'APPLIED'}

    def fields(self, name, doc):
        effective = self.registry.settings.effective
        if name == model.PRIME_FILE:
            values = self.registry.settings.prime or {}
        elif name in MODULE_PREFIX:
            values = effective.get(MODULE_PREFIX[name][:-1], {})
        else:
            values = effective
        template = module_template(name)
        for key, note in note_fields(template):
            value = model.at(values, key, MISSING)
            if value is MISSING:
                continue
            spec = field_spec(name, key, note, effective, self.args, self.registry.journal is not None)
            local = model.at(doc, key, MISSING) is not MISSING
            shown = display_value(name, key, value)
            if key == 'rtsp_url' and shown == '已配置':
                spec.update(editable=False, apply='maintenance')
            inherit = name in (model.SCHEDULER_FILE, model.WAYPOINT_FILE, model.LOGGING_FILE)
            spec.update(value=shown, source='startup' if spec['command_line'] else 'device' if local else 'preset',
                        inheritable=inherit)
            if inherit:
                spec['preset_value'] = display_value(name, key, model.at(template, key))
            yield spec

    def view(self, tenant):
        with self.registry.lock:
            raw = decode(self.modules)
            last = next(iter(reversed(self.history())), None)
            changed = revision(load_modules(self.profile)) != self.version
            undo = last and last['tenant'] == tenant and last['after'] == self.version and self.outcome(last) == 'APPLIED'
            return dict(version=self.version, active=bool(self.registry.active), file_changed=changed,
                        rollback=last['id'] if undo else None,
                        rollback_diff=last['diff'] if undo else [],
                        read_at=int(datetime.now(timezone.utc).timestamp() * 1000),
                        groups=[dict(file=name, label=label, configured=name in raw,
                                     fields=list(self.fields(name, raw.get(name, {})))) for name, label in GROUPS.items()])

    def status(self, tenant, actor, identifier):
        with self.registry.lock:
            for op in reversed(self.history()):
                if op['id'] == identifier and op['tenant'] == tenant and op['actor'] == actor:
                    return self.result(op, self.outcome(op))
        return dict(id=identifier, state='UNKNOWN')

    def probe(self, url):
        if not url:
            raise ValueError('请输入要测试的录像源')
        check_stream(url)
        return dict(state='READY')

    def apply(self, request):
        identifier, tenant, actor = (request[key] for key in ('operation_id', 'tenant', 'actor'))
        if any(not isinstance(v, str) or str(UUID(v)) != v for v in (identifier, tenant, actor)):
            raise ValueError('配置操作身份无效')
        request_data = {k: request.get(k) for k in ('version', 'module', 'changes', 'rollback')}
        fingerprint = hashlib.sha256(encode(request_data)).hexdigest()
        with self.locked():
            history = self.history()
            for op in reversed(history):
                if op['id'] == identifier:
                    if (op['tenant'], op['actor'], op['fingerprint']) != (tenant, actor, fingerprint):
                        raise ConfigConflict('操作编号已使用')
                    return self.result(op, self.outcome(op))
            if request.get('version') != self.version or revision(load_modules(self.profile)) != self.version:
                raise ConfigConflict('配置版本已变化，请读取板端当前值后再操作')
            if self.registry.active:
                raise ConfigConflict('当前任务执行中，请在任务结束后应用')
            name, changes = request.get('module'), request.get('changes')
            undo_id = request.get('rollback')
            if undo_id:
                last = history[-1] if history else None
                if not last or last['id'] != undo_id or last['tenant'] != tenant or last['after'] != self.version:
                    raise ConfigConflict('上一版配置已变化，请重新读取')
                name, changes = last['module'], last['undo']
            if name not in GROUPS or name == model.PRIME_FILE or not isinstance(changes, dict) or not changes:
                raise ValueError('请选择一个可编辑模块与要修改的字段')
            documents = decode(self.modules)
            doc = documents.setdefault(name, {})
            fields = {field['key']: field for field in self.fields(name, doc) if field['editable']}
            if not changes.keys() <= fields.keys():
                raise ValueError('修改包含只读或未知配置项')
            before = copy.deepcopy(doc)
            undo = {}
            for key, value in changes.items():
                spec = fields[key]
                if value is None:
                    if not spec['inheritable']:
                        raise ValueError(f"{spec['label']} 须填写现场值")
                elif spec['kind'] == 'number':
                    if type(value) not in (int, float) or abs(value) > sys.float_info.max or not math.isfinite(value):
                        raise ValueError(f"{spec['label']} 须为数值")
                elif not isinstance(value, str):
                    raise ValueError(f"{spec['label']} 须为字符串")
                undo[key] = model.at(before, key, None)
                update_field(doc, key, value)
                if value is not None:
                    *parents, leaf = key.split('.')
                    container = model.at(doc, '.'.join(parents)) if parents else doc
                    container.setdefault('_说明_' + leaf, spec['description'])
            if doc == before:
                raise ValueError('没有需要应用的修改')
            updated = load_service(self.args, documents)
            if name == model.SOURCE_FILE:
                check_stream(changes['rtsp_url'])
            candidate = {**self.modules, name: encode(doc)}
            new_version = revision(candidate)
            diff = []
            updated_values = updated.effective
            if name in MODULE_PREFIX:
                updated_values = updated_values[MODULE_PREFIX[name][:-1]]
            for key in changes:
                diff.append(dict(key=key, label=fields[key]['label'], before=fields[key]['value'],
                                 after=display_value(name, key, model.at(updated_values, key))))
            if history:
                history[-1]['state'] = self.outcome(history[-1])
            operation = dict(id=identifier, tenant=tenant, actor=actor, fingerprint=fingerprint,
                             module=name, before=self.version, after=new_version, undo=undo, diff=diff,
                             at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
            # Persist intent before the single module rename. On boot the loaded revision resolves the intent.
            atomic_write(self.history_path, encode([*history[-(LIMIT - 1):], operation]))
            atomic_write(self.profile.with_name(name), candidate[name])
            self.publish(name, changes, updated)
            self.modules, self.version = candidate, new_version
            LOG.info('PCB config applied operation=%s tenant=%s actor=%s module=%s revision=%s',
                     identifier, tenant, actor, name, new_version)
            return self.result(operation, 'APPLIED')

    def publish(self, name, changes, updated):
        running = self.registry.settings
        if name == model.SCHEDULER_FILE:
            running.flight, running.gimbal = updated.flight, updated.gimbal
            self.registry.cameras.settings = updated.gimbal
            self.registry.ground_evidence = None
        elif name == model.WAYPOINT_FILE:
            running.arrival, running.max_waypoints, running.mission = updated.arrival, updated.max_waypoints, updated.mission
            self.registry.arrival, self.registry.max_waypoints = updated.arrival, updated.max_waypoints
        elif name == model.LOGGING_FILE:
            # The writer and uploader share this mapping. Existing samples keep their window boundary.
            running.logging.update({key: updated.logging[key] for key in changes})
        else:
            running.recording = updated.recording
            if name == model.MEDIA_FILE:
                running.media_storage = updated.media_storage
                if changes.keys() - {'recording.segment_s', 'recording.start_wait_s'}:
                    self.registry.media_storage.update_policy(updated.media_storage)
        running.effective = updated.effective
