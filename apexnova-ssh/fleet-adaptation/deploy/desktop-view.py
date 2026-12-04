#!/usr/bin/env python3
"""Verify the independent follow views, or set up the original overview."""
import argparse
import ctypes as c
import json
import os
from pathlib import Path
import re
import subprocess
import time

ROOT = Path('/srv/apexnova/drone-sim')
p = argparse.ArgumentParser()
p.add_argument('--display', default=':1')
p.add_argument('--xauthority', default='/run/user/1000/gdm/Xauthority')
a = p.parse_args()
os.environ.update(DISPLAY=a.display, XAUTHORITY=a.xauthority)


def place(window, geometry):
    # Bypass windows are deliberately fixed to their screen column. Move after
    # mapping because Qt / the WM can restore a stale position during show().
    x = c.CDLL('libX11.so.6')
    x.XOpenDisplay.argtypes = [c.c_char_p]
    x.XOpenDisplay.restype = c.c_void_p
    x.XMoveResizeWindow.argtypes = [c.c_void_p, c.c_ulong, c.c_int, c.c_int, c.c_uint, c.c_uint]
    x.XRaiseWindow.argtypes = [c.c_void_p, c.c_ulong]
    x.XFlush.argtypes = x.XCloseDisplay.argtypes = [c.c_void_p]
    display = x.XOpenDisplay(None)
    if not display:
        raise RuntimeError('Desktop display unavailable')
    try:
        x.XMoveResizeWindow(display, int(window, 16), *geometry)
        x.XRaiseWindow(display, int(window, 16))
        x.XFlush(display)
    finally:
        x.XCloseDisplay(display)


config = json.loads((ROOT/'deploy/fleet-view.json').read_text())
if config['layout'] == 'overview':
    subprocess.run(['python3', str(ROOT/'deploy/desktop-overview.py'), '--display', a.display, '--xauthority', a.xauthority], check=True)
else:
    manifest_path = ROOT/'desktop/cache/fleet-view/views.json'
    deadline = time.monotonic()+90
    while time.monotonic() < deadline:
        tree = subprocess.check_output(['xwininfo', '-root', '-tree'], text=True)
        manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else None
        windows = []
        if manifest:
            for view in manifest['views']:
                match = re.search(r'(0x[0-9a-fA-F]+) "'+re.escape(view['window_title'])+'"', tree)
                if not match:
                    break
                info = subprocess.check_output(['xwininfo', '-id', match[1]], text=True)
                def number(label):
                    return int(re.search(re.escape(label)+r'\s*:\s*(-?\d+)', info)[1])
                actual = [number('Absolute upper-left X'), number('Absolute upper-left Y'), number('Width'), number('Height')]
                if actual != view['geometry'] or 'IsViewable' not in info:
                    if 'Override Redirect State: yes' in info:
                        place(match[1], view['geometry'])
                    break
                windows.append({**view, 'window_id': match[1], 'actual_geometry': actual})
            if len(windows) == len(manifest['views']):
                evidence = {**manifest, 'display': a.display, 'views': windows}
                (ROOT/'evidence/desktop-view.json').write_text(json.dumps(evidence, indent=2)+'\n')
                print(json.dumps(evidence, indent=2))
                break
        time.sleep(.5)
    else:
        raise RuntimeError('Independent follow windows did not reach the configured layout')
