"""Stage a split scheduler profile without touching live files or services."""
import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from pcb import media_storage
from pcb.config_model import (LOGGING_FILE, MEDIA_FILE, PRIME_FILE, SCHEDULER_FILE, SCHEDULER_KEYS,
                              SOURCE_FILE, WAYPOINT_FILE, WAYPOINT_KEYS, effective_config, load_profile,
                              merge, read_options, split_profile, validate_config)

ROOT = Path(__file__).resolve().parents[1]


def annotated(doc, sample):
    result = {key: value for key, value in sample.items() if key == '_说明' or (
        key.startswith('_说明_') and (key[4:] in doc or key[4:] in ('unarchived', 'write_guard')))}
    for key, value in doc.items():
        result[key] = annotated(value, sample.get(key, {})) if isinstance(value, dict) and isinstance(
            sample.get(key), dict) else value
    return result


def migrate(source, output):
    if split_profile(source):
        raise ValueError('输入应为旧调度器配置')
    if output.exists():
        raise FileExistsError('输出目录已存在；请选择一个新目录')
    old = load_profile(source)
    unknown = old.keys() - SCHEDULER_KEYS - WAYPOINT_KEYS - {'logging', 'media_storage', 'recording', 'photo_retention'}
    if unknown:
        raise ValueError(f'旧配置存在未归类项：{sorted(unknown)}')
    base = effective_config(old)
    modules = {SCHEDULER_FILE: {k: old[k] for k in sorted(SCHEDULER_KEYS & old.keys())},
               WAYPOINT_FILE: {k: old[k] for k in sorted(WAYPOINT_KEYS & old.keys())},
               LOGGING_FILE: old.get('logging', {})}
    unified = old.get('media_storage')
    if unified is not None:
        unified = dict(media_storage.configuration(unified))
        recording = merge(base['recording'], unified.pop('recording', {}))
        unified['recording'] = {k: recording[k] for k in ('segment_s', 'start_wait_s')}
        modules[MEDIA_FILE] = unified
        modules[SOURCE_FILE] = {'rtsp_url': recording['rtsp_url']}
        base['recording'] = recording
    elif (base['flight']['mode'] == 'real' or old.get('recording') or old.get('photo_retention')):
        raise ValueError('旧配置未启用统一媒体策略；请先确认媒体策略，避免迁移改变保留或录像行为')
    old_prime = source.with_name('prime.json')
    if old_prime.is_file():
        prime = read_options(old_prime)
        if prime.get('device_id') != base['service']['device_id']:
            raise ValueError('调度设备编号与 Prime 注册号不一致')
        modules[PRIME_FILE] = prime
    validate_config(base)

    with TemporaryDirectory(prefix='.scheduler-conf-', dir=output.parent) as directory:
        stage = Path(directory) / 'conf'
        stage.mkdir(mode=0o700)
        for name, doc in modules.items():
            template = ROOT / ('pcb/presets' if name in (SCHEDULER_FILE, WAYPOINT_FILE, LOGGING_FILE)
                               else 'conf/examples/c12') / name
            notes = json.loads(template.read_text(encoding='utf-8'))
            filename = stage / name
            with os.fdopen(os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as file:
                json.dump(annotated(doc, notes), file, ensure_ascii=False, indent=2, allow_nan=False)
                file.write('\n')
        migrated = effective_config(load_profile(stage / SCHEDULER_FILE))
        validate_config(migrated)
        if unified is not None:
            media_storage.configuration(migrated['media_storage'])
        for key in SCHEDULER_KEYS | WAYPOINT_KEYS | {'logging'}:
            if base[key] != migrated[key]:
                raise ValueError(f'迁移改变了有效配置：{key}')
        for key in ('rtsp_url', 'segment_s', 'start_wait_s'):
            if base['recording'][key] != migrated['recording'][key]:
                raise ValueError(f'迁移改变了有效配置：recording.{key}')
        (stage / 'README.md').write_bytes((ROOT / 'conf/README.md').read_bytes())
        # Claim the destination explicitly; do not replace an existing directory.
        output.mkdir(mode=0o700)
        for file in stage.iterdir():
            file.replace(output / file.name)


def main():
    parser = argparse.ArgumentParser(description='生成调度器分模块配置；不修改旧配置或重启服务')
    parser.add_argument('source', type=Path, help='旧调度器配置文件')
    parser.add_argument('output', type=Path, help='新的暂存目录（父目录须已存在）')
    args = parser.parse_args()
    try:
        migrate(args.source, args.output)
    except (OSError, KeyError, ValueError, TypeError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
