#!/usr/bin/env python3
"""Local lifecycle for the isolated official Iris / Copter SITL environment."""
import argparse
import datetime
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

ROOT = Path('/home/sim/ardupilot-gazebo')
STATE = ROOT / 'run/processes.json'

def alive(entry):
    try:
        stat = Path('/proc/%d/stat' % entry['pid']).read_text().rsplit(')',1)[1].split()
        return stat[0] != 'Z' and stat[19] == entry['start_ticks'] and os.getpgid(entry['pid']) == entry['pid']
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False

def load():
    return json.loads(STATE.read_text()) if STATE.exists() else {}

def members(group):
    found=[]
    for p in Path('/proc').iterdir():
        if not p.name.isdigit():continue
        try:
            if os.getpgid(int(p.name))==group:
                stat=(p/'stat').read_text().rsplit(')',1)[1].split()
                found.append({'pid':int(p.name),'start_ticks':stat[19],'group':group})
        except (OSError,ProcessLookupError):pass
    return found

def member_alive(entry):
    try:
        stat=Path('/proc/%d/stat'%entry['pid']).read_text().rsplit(')',1)[1].split()
        return stat[0]!='Z' and stat[19]==entry['start_ticks'] and os.getpgid(entry['pid'])==entry['group']
    except (OSError,ProcessLookupError):return False

def stop():
    state=load()
    groups={e['pid']:members(e['pid']) for e in state.values() if alive(e)}
    for group,items in groups.items():
        if any(member_alive(x) for x in items):os.killpg(group,signal.SIGTERM)
    end=time.monotonic()+8
    while time.monotonic()<end and any(member_alive(x) for items in groups.values() for x in items):time.sleep(.2)
    for group,items in groups.items():
        if any(member_alive(x) for x in items):os.killpg(group,signal.SIGKILL)
    end=time.monotonic()+3
    while time.monotonic()<end and any(member_alive(x) for items in groups.values() for x in items):time.sleep(.1)
    if any(member_alive(x) for items in groups.values() for x in items):raise RuntimeError('Some simulation processes did not stop; metadata retained.')
    STATE.unlink(missing_ok=True)
    print('Stopped only this simulation; recorded process groups have no live members.')

def start(gui=True):
    previous = load()
    if any(alive(e) for e in previous.values()):
        raise RuntimeError('Simulation already running; use status or stop first.')
    for port in (5760, 14580, 9002, 9003):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM if port == 5760 else socket.SOCK_DGRAM) as probe:
            if port==5760:probe.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            probe.bind(('127.0.0.1', port))
    run = ROOT / 'run' / datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    run.mkdir()
    state = {}
    def launch(name, command, cwd=None):
        with (run / (name + '.log')).open('w') as log:
            p = subprocess.Popen(command, cwd=cwd or run, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        state[name] = {'pid':p.pid, 'start_ticks':Path('/proc/%d/stat' % p.pid).read_text().rsplit(')',1)[1].split()[19], 'run':str(run)}
        STATE.write_text(json.dumps(state, indent=2))
        return p
    try:
        server_command = ['gz', 'sim', '-s', '-r', '-v', '3']
        if os.environ.get('SIM_HEADLESS_RENDERING') == '1':
            server_command.append('--headless-rendering')
        server_command.append(os.environ.get('SIM_WORLD', 'iris_runway.sdf'))
        launch('gazebo-server', server_command)
        binary = ROOT / 'src/ardupilot/build/sitl/bin/arducopter'
        defaults = ROOT / 'src/ardupilot/Tools/autotest/default_params'
        runtime_path = ROOT / 'config/fleet/runtime.json'
        if runtime_path.exists():
            runtime = json.loads(runtime_path.read_text())
            for index, vehicle in enumerate(runtime['vehicles']):
                state_dir = ROOT / 'config/fleet/state' / vehicle['name']
                state_dir.mkdir(parents=True, exist_ok=True)
                home = vehicle['home']
                # World coordinates already carry the spawn offset. ArduPilot's
                # JSON backend derives GPS from that offset relative to world Home.
                origin = json.loads((ROOT/'config/fleet/origin.json').read_text())
                location = ','.join(map(str, [origin['latitude'],origin['longitude'],origin['altitude_m'],0]))
                command = [sys.executable, str(ROOT/'scripts/sitl-parent.py'), str(binary),
                    '--model','JSON','--speedup','1','--home',location,'--sim-address','127.0.0.1',
                    '--instance',str(vehicle['instance']),'--sysid',str(vehicle['sysid']),
                    '--defaults',str(defaults/'copter.parm')+','+str(defaults/'gazebo-iris.parm')+','+str(ROOT/'config/fleet/simulation.parm')]
                launch('sitl' if index == 0 else 'sitl-'+vehicle['name'], command, state_dir)
        else:
            launch('sitl', [sys.executable, str(ROOT/'scripts/sitl-parent.py'), str(binary), '--model','JSON','--speedup','1','--home','22.7705969,108.3715888,88,0','--sim-address','127.0.0.1','--defaults',str(defaults/'copter.parm')+','+str(defaults/'gazebo-iris.parm')])
        if gui:
            launch('gazebo-gui',['gz','sim','-g','-v','2'])
        (ROOT/'run/latest.txt').write_text(str(run)+'\n')
        print('Started. Run directory:', run)
        print('MAVProxy: bash /home/sim/ardupilot-gazebo/scripts/mavproxy.sh')
    except Exception:
        stop()
        raise

if __name__ == '__main__':
    p=argparse.ArgumentParser()
    p.add_argument('action',choices=['start','stop','reset','status'])
    p.add_argument('--no-gui',action='store_true')
    args=p.parse_args()
    if args.action=='stop': stop()
    elif args.action=='start': start(not args.no_gui)
    elif args.action=='reset':
        stop()
        start(not args.no_gui)
    else:
        print(json.dumps({name:{**e,'alive':alive(e)} for name,e in load().items()},indent=2))
