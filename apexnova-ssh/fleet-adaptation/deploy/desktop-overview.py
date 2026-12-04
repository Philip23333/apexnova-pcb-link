#!/usr/bin/env python3
"""Fullscreen Gazebo on physical X11 display and follow Iris at close range."""
import argparse,ctypes as c,json,os,re,subprocess,time
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--display',default=':1');p.add_argument('--xauthority',default='/run/user/1000/gdm/Xauthority');a=p.parse_args()
os.environ.update(DISPLAY=a.display,XAUTHORITY=a.xauthority)
root=Path('/srv/apexnova/drone-sim');deadline=time.monotonic()+25;windows=[]
while time.monotonic()<deadline:
 tree=subprocess.check_output(['xwininfo','-root','-tree'],text=True)
 windows=re.findall(r'(0x[0-9a-fA-F]+) "Gazebo Sim"',tree)
 if windows:break
 time.sleep(.3)
if len(windows)!=1:raise RuntimeError('Expected one Gazebo Sim window on physical display')
window=int(windows[0],16)
class Data(c.Union):_fields_=[('b',c.c_char*20),('s',c.c_short*10),('l',c.c_long*5)]
class Message(c.Structure):_fields_=[('type',c.c_int),('serial',c.c_ulong),('send_event',c.c_int),('display',c.c_void_p),('window',c.c_ulong),('message_type',c.c_ulong),('format',c.c_int),('data',Data)]
class Event(c.Union):_fields_=[('xclient',Message),('pad',c.c_long*24)]
x=c.CDLL('libX11.so.6');x.XOpenDisplay.argtypes=[c.c_char_p];x.XOpenDisplay.restype=c.c_void_p;x.XDefaultRootWindow.argtypes=[c.c_void_p];x.XDefaultRootWindow.restype=c.c_ulong;x.XInternAtom.argtypes=[c.c_void_p,c.c_char_p,c.c_int];x.XInternAtom.restype=c.c_ulong;x.XSendEvent.argtypes=[c.c_void_p,c.c_ulong,c.c_int,c.c_long,c.POINTER(Event)];x.XFlush.argtypes=[c.c_void_p];x.XCloseDisplay.argtypes=[c.c_void_p]
d=x.XOpenDisplay(None)
if not d:raise RuntimeError('Physical X11 display unavailable')
r=x.XDefaultRootWindow(d)
def atom(s):return x.XInternAtom(d,s.encode(),0)
def send(name,values):
 event=Event();event.xclient.type=33;event.xclient.send_event=1;event.xclient.display=d;event.xclient.window=window;event.xclient.message_type=atom(name);event.xclient.format=32
 for i,v in enumerate(values):event.xclient.data.l[i]=v
 if not x.XSendEvent(d,r,0,(1<<19)|(1<<20),c.byref(event)):raise RuntimeError('XSendEvent failed')
send('_NET_WM_STATE',[1,atom('_NET_WM_STATE_FULLSCREEN'),0,1,0]);send('_NET_ACTIVE_WINDOW',[1,0,0,0,0]);x.XFlush(d);x.XCloseDisplay(d)
def gazebo(args,timeout=15):
 import shlex
 command='source /opt/server-deploy/env.server.sh; '+shlex.join(['gz']+args)
 result=subprocess.run(['docker','exec','apexnova-drone-gui','bash','-lc',command],text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
 if result.returncode:raise RuntimeError(result.stderr+result.stdout)
 return result.stdout
# Wait for camera tracking plugin and subscription discovery.
end=time.monotonic()+15
while True:
 try:
  info=gazebo(['topic','-i','-t','/gui/track'])
  if 'CameraTrack' in info:break
 except RuntimeError:pass
 if time.monotonic()>end:raise RuntimeError('Camera tracking plugin not ready')
 time.sleep(.3)
runtime_path=root/'workspace/ardupilot-gazebo/config/fleet/runtime.json'
fleet=json.loads(runtime_path.read_text()) if runtime_path.exists() else None
target=fleet['vehicles'][0]['model_name'] if fleet else 'iris_with_gimbal'
offset=[-12,-16,10] if fleet and len(fleet['vehicles'])>1 else [-2.6,-1.7,1.5]
request='track_mode: FOLLOW follow_target {name: "iris_with_gimbal"} track_target {name: "iris_with_gimbal"} follow_offset {x: -2.6 y: -1.7 z: 1.5} track_offset {x: 0 y: 0 z: 0.2} follow_pgain: 0.08 track_pgain: 0.08'
request=request.replace('iris_with_gimbal',target).replace('x: -2.6 y: -1.7 z: 1.5',f'x: {offset[0]} y: {offset[1]} z: {offset[2]}')
gazebo(['topic','-t','/gui/track','-m','gz.msgs.CameraTrack','-p',request]);time.sleep(1)
tracked=json.JSONDecoder().raw_decode(gazebo(['topic','-e','--json-output','-t','/gui/currently_tracked','-n','1']).lstrip())[0]
if tracked.get('trackMode')!='FOLLOW' or tracked.get('followTarget',{}).get('name')!=target:raise RuntimeError('Camera follow acknowledgement mismatch: '+repr(tracked))
info=subprocess.check_output(['xwininfo','-id',windows[0]],text=True);wm=subprocess.check_output(['xprop','-id',windows[0],'_NET_WM_STATE'],text=True)
if '_NET_WM_STATE_FULLSCREEN' not in wm or 'IsViewable' not in info:raise RuntimeError('Fullscreen window not visible')
def number(label):return int(re.search(re.escape(label)+r'\s*:\s*(-?\d+)',info).group(1))
view={'display':a.display,'window_id':windows[0],'fullscreen':True,'window_size':[number('Width'),number('Height')],'camera_follow':tracked,'configured_follow_offset_m':offset,'follow_gain':.08,'look_at_gain':.08}
(root/'evidence/desktop-view.json').write_text(json.dumps(view,indent=2)+'\n')
print(json.dumps(view,indent=2))
