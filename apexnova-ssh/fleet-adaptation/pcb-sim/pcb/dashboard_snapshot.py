"""Bounded, read-only PCB observation carried by the existing health uplink."""
import os
import platform
import shutil
import time
from pathlib import Path


class DashboardSnapshot:
    def __init__(self, registry, business_enabled=False):
        self.registry = registry
        self.business_enabled = business_enabled
        self.started = time.monotonic()
        self.cpu_previous = None
        self.process_previous = (time.monotonic(), time.process_time())
        self.last_ack = None

    def acknowledged(self):
        self.last_ack = time.time()

    def resources(self):
        metrics = dict(cpu_pct=None, memory_used_bytes=None, memory_total_bytes=None,
                       disk_used_bytes=None, disk_total_bytes=None, temperature_c=None,
                       system_uptime_s=None, process_cpu_pct=None, process_rss_bytes=None)
        try:
            ticks = [int(n) for n in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
            total, idle = sum(ticks), ticks[3] + ticks[4]
            if self.cpu_previous and total > self.cpu_previous[0]:
                metrics['cpu_pct'] = round(100 * (1 - (idle - self.cpu_previous[1]) /
                                                        (total - self.cpu_previous[0])), 1)
            self.cpu_previous = (total, idle)
            memory = {line.split(':')[0]: int(line.split()[1]) * 1024
                      for line in Path('/proc/meminfo').read_text().splitlines()}
            metrics['memory_total_bytes'] = memory['MemTotal']
            metrics['memory_used_bytes'] = memory['MemTotal'] - memory['MemAvailable']
            metrics['system_uptime_s'] = float(Path('/proc/uptime').read_text().split()[0])
            status = Path('/proc/self/status').read_text().splitlines()
            rss = next(line for line in status if line.startswith('VmRSS:'))
            metrics['process_rss_bytes'] = int(rss.split()[1]) * 1024
        except (OSError, ValueError, KeyError, StopIteration):
            pass
        try:
            disk = shutil.disk_usage(self.registry.root)
            metrics.update(disk_used_bytes=disk.used, disk_total_bytes=disk.total)
        except OSError:
            pass
        # Only CPU/SoC zones are used. Other thermal zones may describe unrelated sensors.
        for zone in sorted(Path('/sys/class/thermal').glob('thermal_zone*')):
            try:
                kind = (zone / 'type').read_text().strip().lower()
                if any(name in kind for name in ('cpu', 'soc', 'package')):
                    value = float((zone / 'temp').read_text()) / 1000
                    if -40 <= value <= 150:
                        metrics['temperature_c'] = value
                        break
            except (OSError, ValueError):
                continue
        now, cpu = time.monotonic(), time.process_time()
        elapsed = now - self.process_previous[0]
        if elapsed > 0:
            metrics['process_cpu_pct'] = round(100 * (cpu - self.process_previous[1]) / elapsed, 1)
        self.process_previous = (now, cpu)
        return metrics

    def snapshot(self, telemetry):
        registry = self.registry
        with registry.lock:
            active = registry.active
            run = registry.runs.get(active, {}) if active else {}
            task = dict(id=active, state=run.get('status', 'IDLE'), phase=None)
            if run.get('events'):
                task['phase'] = str(run['events'][-1].get('type', ''))[:80]
            events = []
            # Registry preserves insertion order. Restrict both work and payload size.
            for run_id in list(registry.runs)[-10:]:
                for event in registry.runs[run_id].get('events', [])[-20:]:
                    kind = str(event.get('type', 'UNKNOWN'))[:80]
                    events.append(dict(id=str(run_id)[:80] + '-' + str(event.get('id', ''))[:20],
                                       at=str(event.get('at', ''))[:40], source='mission',
                                       level='ERROR' if 'FAIL' in kind else 'INFO',
                                       message=kind, task_id=str(run_id)[:80]))
        events = sorted(events, key=lambda event: event['at'])[-20:]
        connected = telemetry.get('connected') is True
        modules = [dict(name='任务调度', state='running', detail=task['state']),
                   dict(name='飞控遥测', state='running' if connected else 'warning',
                        detail=str(telemetry.get('state', '未连接'))[:100]),
                   dict(name='任务日志', state='running' if registry.journal else 'disabled',
                        detail='已启用' if registry.journal else '未启用'),
                   dict(name='业务链路', state='enabled' if self.business_enabled else 'disabled',
                        detail='已启用' if self.business_enabled else '未启用')]
        store = getattr(registry, 'media_storage', None)
        if store:
            modules.append(dict(name='任务媒体存储', state='warning' if store.warning else 'running',
                                detail=store.warning or '已启用'))
        return dict(schema_version=1, sampled_at_ms=int(time.time() * 1000),
                    system=dict(hostname=platform.node(), os=platform.system(), kernel=platform.release(),
                                architecture=platform.machine(), version=os.environ.get('PCB_VERSION'),
                                program_uptime_s=round(time.monotonic() - self.started)),
                    resources=self.resources(), task=task, modules=modules,
                    connections=[dict(name='Prime 遥测上报', state='connected',
                                      last_ack_at_ms=int(self.last_ack * 1000) if self.last_ack else None),
                                 dict(name='飞控遥测', state='connected' if connected else 'disconnected',
                                      heartbeat_age_s=telemetry.get('heartbeat_age_s'))], events=events)
