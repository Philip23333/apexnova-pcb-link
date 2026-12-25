"""Retention for archived scheduler JPEG copies. Camera media is never touched."""
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import shutil
import tempfile
import time
from uuid import UUID

from .config_model import defaults
from . import media_storage

LOG = logging.getLogger(__name__)
DEFAULT_POLICY = defaults()['photo_retention']


def _verified(registry, device, run_id, capture, size, sha, kind='photo'):
    if str(UUID(run_id)) != run_id or str(UUID(capture)) != capture:
        raise ValueError('invalid photo identity')
    with registry.lock:
        run = registry.runs[run_id]
        if (run['status'] not in ('FAILED', 'SUCCEEDED') or run['pack']['device_id'] != device
                or run['pack']['run_id'] != run_id or registry.active == run_id):
            raise ValueError('run mismatch or still active')
        photos = [p for p in run.get(kind + 's', []) if p['capture_id'] == capture]
        if (len(photos) != 1 or photos[0]['size_bytes'] != size or photos[0]['sha256'] != sha
                or type(size) is not int or size <= 0):
            raise ValueError('metadata mismatch')
    directory = media_storage.directory(registry, kind, run_id)
    image = directory / (capture + ('.jpg' if kind == 'photo' else '.mp4'))
    if directory.is_symlink() or image.is_symlink() or not image.is_file() or image.stat().st_size != size:
        raise ValueError('invalid photo path')
    digest = hashlib.sha256()
    with image.open('rb') as source:
        for chunk in iter(lambda: source.read(262144), b''):
            digest.update(chunk)
    if digest.hexdigest() != sha:
        raise ValueError('checksum mismatch')
    return image


def confirm(registry, device, run_id, capture, size, sha, kind='photo'):
    image = _verified(registry, device, run_id, capture, size, sha, kind)
    marker = archive_marker(image, kind)
    receipt = dict(device=device, run_id=run_id, capture=capture, size=size, sha=sha)
    if marker.is_symlink():
        raise ValueError('invalid marker')
    if marker.exists():
        previous = json.loads(marker.read_text(encoding='utf-8'))
        previous.pop('confirmed_at')
        if previous != receipt:
            raise ValueError('receipt conflict')
        return
    with tempfile.NamedTemporaryFile('w', dir=image.parent, delete=False, encoding='utf-8') as tmp:
        json.dump(dict(receipt, confirmed_at=time.time()), tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.link(tmp.name, marker)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def archive_marker(image, kind):
    return image.with_suffix('.archived.json' if kind == 'photo' else '.video-archived.json')


def sweep(registry, device, policy=DEFAULT_POLICY, kind='photo', current=lambda: True):
    keep_seconds = policy['keep_days'] * 86400
    space = shutil.disk_usage(registry.root)
    if space.free < space.total * policy['low_space_pct'] / 100:
        LOG.warning('PCB photo space low free_bytes=%d total_bytes=%d', space.free, space.total)
    store = getattr(registry, 'media_storage', None)
    roots = [registry.root]
    if store:
        roots.append(store.directory(kind))
    marker_suffix = '.archived.json' if kind == 'photo' else '.video-archived.json'
    for marker in (path for root in roots for path in root.glob('*/*' + marker_suffix)):
        if registry.active is not None:
            return
        try:
            if marker.is_symlink() or marker.parent.is_symlink() or not marker.is_file():
                continue
            receipt = json.loads(marker.read_text(encoding='utf-8'))
            confirmed = receipt.pop('confirmed_at')
            if (not math.isfinite(confirmed) or confirmed <= 0 or time.time() - confirmed < keep_seconds
                    or receipt['device'] != device or marker.parent.name != receipt['run_id']
                    or marker.name != receipt['capture'] + marker_suffix):
                continue
            image = _verified(registry, **receipt, kind=kind)
            with registry.lock:
                if (registry.active is None and current() and not image.is_symlink()
                        and not image.parent.is_symlink()):
                    image.unlink()
                    marker.unlink()
                    LOG.info('Expired archived PCB %s %s', kind, image.name)
        except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError) as error:
            LOG.warning('Keeping PCB photo %s: %s', marker.name, type(error).__name__)


def maintain(registry, device, policy=None):
    policy = DEFAULT_POLICY if policy is None else policy
    while True:
        try:
            sweep(registry, device, policy)
        except OSError:
            LOG.exception('PCB photo storage unavailable')
        time.sleep(policy['sweep_interval_s'])
