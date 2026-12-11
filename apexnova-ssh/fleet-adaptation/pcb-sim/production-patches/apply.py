"""Apply the verified driver extension patches to a local production checkout."""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='Directory containing webcontrol/')
    parser.add_argument('--check', action='store_true', help='Verify hashes and patch applicability')
    args = parser.parse_args()
    source = Path(__file__).resolve().parent
    root = args.root.resolve()
    manifest = json.loads((source / 'manifest.json').read_text())
    pending = []
    for name, expected in manifest.items():
        path = root / 'webcontrol' / name
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest == expected['sha256_after']:
            continue
        if digest != expected['sha256_before']:
            parser.error(f'{path} differs from the reviewed production source')
        pending.append(str(source / (name + '.patch')))
    if pending:
        subprocess.run(['git', 'apply', '--check', *pending], cwd=root, check=True)
        if not args.check:
            subprocess.run(['git', 'apply', *pending], cwd=root, check=True)
    for name, expected in manifest.items():
        digest = hashlib.sha256((root / 'webcontrol' / name).read_bytes()).hexdigest()
        target = expected['sha256_before'] if args.check and str(source / (name + '.patch')) in pending else expected['sha256_after']
        if digest != target:
            raise RuntimeError(f'{name} hash verification failed')
    print('Driver patches verified' if args.check else 'Driver extensions ready')


if __name__ == '__main__':
    main()
