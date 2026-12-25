"""PCB-local task media quota and archive retention."""
import logging
import os
import shutil
import threading
from pathlib import Path

MAX_SIZE_GB = 2**63 / 10**9
MAX_SIZE_GIB = 2**63 / 2**30

LOG = logging.getLogger(__name__)


class SpaceLimit(RuntimeError):
    pass


class MediaStorage:
    def __init__(self, config, base):
        self.root = (base / config['directory']).resolve()
        self.warning = None
        self.changed = threading.Event()
        self.generation = 0
        self.update_policy(config)
        for kind in ('photo', 'video'):
            self.directory(kind).mkdir(parents=True, exist_ok=True)

    def update_policy(self, config):
        self.quota = {name: int(config[f'{name}_quota_gb'] * 10**9)
                      for name in ('total', 'photo', 'video')}
        self.reserve = int(config['min_filesystem_free_gib'] * 2**30)
        self.warn = config['warn_usage_pct']
        self.keep_days = config['keep_days']
        self.interval = config['sweep_interval_s']
        self.generation += 1
        self.changed.set()

    def directory(self, kind, run_id=None):
        parent = self.root / (kind + 's')
        return parent / run_id if run_id else parent

    def usage(self):
        def fail(error):
            raise error

        def size(root):
            total = 0
            for directory, _, files in os.walk(root, onerror=fail):
                for name in files:
                    path = Path(directory) / name
                    try:
                        if not path.is_symlink():
                            total += path.stat().st_size
                    except FileNotFoundError:
                        pass  # A segment may be renamed or an archived file removed.
            return total

        used = {k: size(self.directory(k)) for k in ('photo', 'video')}
        used['total'] = sum(used.values())
        return used, shutil.disk_usage(self.root).free

    def check_write(self, kind, size=1):
        used, free = self.usage()
        if any(used[k] + size > self.quota[k] for k in (kind, 'total')) or free - size < self.reserve:
            self.update_warning(used, free)
            raise SpaceLimit('PCB 任务媒体配额或分区保留空间不足')

    def inspect(self):
        self.update_warning(*self.usage())

    def update_warning(self, used, free):
        limits = [f'{k} {used[k] * 100 / self.quota[k]:.1f}%' for k in self.quota
                  if used[k] * 100 >= self.quota[k] * self.warn]
        if free < self.reserve:
            limits.append('分区剩余空间低于保留值')
        warning = '任务媒体空间预警：' + '，'.join(limits) if limits else None
        if warning and not self.warning:
            LOG.warning('%s', warning)
        self.warning = warning


def configuration(config):
    if not isinstance(config, dict) or not isinstance(config.get('directory'), str) or not config['directory'].strip():
        raise ValueError('media_storage.directory 须为非空路径')
    limits = dict(total_quota_gb=MAX_SIZE_GB, photo_quota_gb=MAX_SIZE_GB, video_quota_gb=MAX_SIZE_GB,
                  min_filesystem_free_gib=MAX_SIZE_GIB, warn_usage_pct=100)
    for key, limit in limits.items():
        value = config.get(key)
        if type(value) not in (int, float) or not 0 < value <= limit:
            raise ValueError(f'media_storage.{key} 须为大于 0 且不超过 {limit:g} 的数值')
    if (config['photo_quota_gb'] + config['video_quota_gb'] > config['total_quota_gb']
            or any(config[k] * 10**9 < 1 for k in ('photo_quota_gb', 'video_quota_gb'))):
        raise ValueError('media_storage 配额或告警阈值无效')
    for key, low, high in (('keep_days', 1, 7), ('sweep_interval_s', 60, 86400)):
        value = config.get(key)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f'media_storage.{key} 须为 {low}–{high} 的整数')
    if not isinstance(config.get('recording', {}), dict):
        raise ValueError('media_storage.recording 须为 JSON 对象')
    return config


def directory(registry, kind, run_id):
    store = getattr(registry, 'media_storage', None)
    if store:
        target = store.directory(kind, run_id)
        if target.is_dir():
            return target
    return registry.root / run_id  # Previously created runs stay readable.


def maintain(registry, device):
    from . import photo_retention
    store = registry.media_storage
    while True:
        try:
            with registry.lock:
                generation = store.generation
                policy = dict(keep_days=store.keep_days, low_space_pct=0)
                store.changed.clear()
            current = lambda: store.generation == generation
            photo_retention.sweep(registry, device, policy, current=current)
            photo_retention.sweep(registry, device, policy, kind='video', current=current)
            if current():
                store.inspect()
        except OSError:
            LOG.exception('PCB 任务媒体巡检失败')
        # A policy change starts its own period. It does not trigger immediate deletion.
        while store.changed.wait(store.interval):
            with registry.lock:
                store.changed.clear()
