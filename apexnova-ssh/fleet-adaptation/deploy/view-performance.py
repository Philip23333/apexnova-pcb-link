#!/usr/bin/env python3
"""Sample the existing desktop and simulation; never send flight commands."""
import concurrent.futures
import json
from pathlib import Path
import statistics
import subprocess
import time

ROOT = Path('/srv/apexnova/drone-sim')


def topic(name, count):
    cmd = 'source /opt/server-deploy/env.server.sh; gz topic -e --json-output -t '+name+' -n '+str(count)
    result = subprocess.run(['docker', 'exec', 'apexnova-drone-sim', 'bash', '-lc', cmd],
                            check=True, text=True, capture_output=True, timeout=35)
    return [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]


def resources():
    rows = []
    for _ in range(8):
        gpu = subprocess.check_output(['nvidia-smi', '--query-gpu=utilization.gpu,memory.used',
                                       '--format=csv,noheader,nounits'], text=True).strip()
        docker = subprocess.check_output(['docker', 'stats', '--no-stream', '--format', '{{json .}}',
                                          'apexnova-drone-sim', 'apexnova-drone-gui'], text=True)
        rows.append({'at': time.time(), 'gpu': gpu, 'docker': [json.loads(s) for s in docker.splitlines()]})
    return rows


def summarize(data):
    def stamp(value):
        return float(value.get('sec', 0))+value.get('nsec', 0)/1e9
    start, end = data['stats'][0], data['stats'][-1]
    result = {'real_time_factor': (stamp(end['simTime'])-stamp(start['simTime'])) /
              (stamp(end['realTime'])-stamp(start['realTime'])),
              'sample_seconds': stamp(end['realTime'])-stamp(start['realTime'])}
    result['gpu_utilization_pct'] = statistics.mean(float(r['gpu'].split(',')[0]) for r in data['resources'])
    result['gpu_memory_mib'] = statistics.mean(float(r['gpu'].split(',')[1]) for r in data['resources'])
    for name, key in [('apexnova-drone-gui', 'gui'), ('apexnova-drone-sim', 'simulation')]:
        entries = [d for r in data['resources'] for d in r['docker'] if d['Name'] == name]
        result[key+'_cpu_cores'] = statistics.mean(float(d['CPUPerc'].rstrip('%'))/100 for d in entries)
        # Retain Docker's units to avoid ambiguous GiB / MiB conversion.
        result[key+'_memory'] = entries[-1]['MemUsage'].split(' / ')[0]
    return result


def main():
    runtime = json.loads((ROOT/'workspace/ardupilot-gazebo/config/fleet/runtime.json').read_text())
    with concurrent.futures.ThreadPoolExecutor() as pool:
        stats = pool.submit(topic, '/world/iris_runway/stats', 150)
        resource = pool.submit(resources)
        views = {v['name']: pool.submit(topic, '/fleet/view/'+v['name']+'/status', 15) for v in runtime['vehicles']}
        data = {'stats': stats.result(), 'resources': resource.result(), 'views': {}}
        for name, future in views.items():
            data['views'][name] = [json.loads(m['data']) for m in future.result()]
    expected = {v['name']: v['model_name'] for v in runtime['vehicles']}
    configured_fps = json.loads((ROOT/'deploy/fleet-view.json').read_text())['fps']
    for name, samples in data['views'].items():
        assert len(samples) == 15, (name, 'missing view samples')
        assert all(s['target'] == expected[name] for s in samples), (name, 'wrong follow target')
        assert all(s['render_fps'] >= .75*configured_fps for s in samples), (name, 'slow rendering')
        assert all(s['follow_error_m'] < .2 for s in samples), (name, 'follow lost')
    (ROOT/'evidence/view-split.json').write_text(json.dumps(data, indent=2)+'\n')
    baseline = json.loads((ROOT/'evidence/view-baseline.json').read_text())
    result = {'baseline': summarize(baseline), 'split': summarize(data),
              'views': {name: {'average_fps': statistics.mean(s['render_fps'] for s in samples),
                                'max_follow_error_m': max(s['follow_error_m'] for s in samples),
                                'target': expected[name]} for name, samples in data['views'].items()}}
    (ROOT/'evidence/view-performance.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
