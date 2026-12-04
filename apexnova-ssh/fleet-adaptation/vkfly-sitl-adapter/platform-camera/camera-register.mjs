import { WebSocket } from '../node_modules/ws/wrapper.mjs';
import { readFileSync } from 'node:fs';

const config = JSON.parse(readFileSync(process.argv[2], 'utf8'));
const device = config.deviceId;
const control = `${device}-video`;
let stopping = false;
const sockets = new Set();
const emit = (data) => process.stdout.write(JSON.stringify(data) + '\n');

function connect(id, metadata) {
  if (stopping) return;
  const ws = new WebSocket(config.relayUrl, { handshakeTimeout: 8000, maxPayload: 65536 });
  sockets.add(ws);
  let heartbeat;
  const send = (action, data) => ws.send(JSON.stringify({ action, timestamp: Date.now(), data }));
  ws.on('open', () => send('register', {
    type: 'robot',
    device: { id, type: 6, ...(config.deviceName ? {name: config.deviceName} : {}) },
    channels: metadata ? [{
      name: config.channel, description: '仿真云台相机', resolution: `${config.width??640}x${config.height??480}`, fps: config.fps??15,
      port: 8554, path: `/apexnova/${device}/video/${config.channel}`,
      controlDeviceId: control,
    }] : [],
  }));
  ws.on('message', raw => {
    let message;
    try { message = JSON.parse(raw.toString()); } catch { return; }
    if (message.action === 'register_response') {
      if (message.data?.code !== 0) { ws.close(); return; }
      emit({ type: 'registered', role: metadata ? 'metadata' : 'control' });
      heartbeat = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) send('heartbeat', {});
      }, 15000);
    }
    const data = message.data;
    const p = data?.payload;
    if (!metadata && message.action === 'instruct' && data?.id === control
        && typeof data.source === 'string' && data.source.length > 0
        && p?.command === 'websocket' && p.name === config.channel && typeof p.enabled === 'boolean') {
      emit({ type: 'demand', enabled: p.enabled });
    }
  });
  ws.on('error', () => {});
  ws.on('close', () => {
    clearInterval(heartbeat); sockets.delete(ws);
    if (!metadata) emit({ type: 'control_disconnected' });
    if (!stopping) setTimeout(() => connect(id, metadata), 2000);
  });
}

// Camera and flight endpoints live in separate relay registries. Only the video
// companion receives video commands; the existing MAVLink socket stays intact.
connect(control, false);
connect(device, true);
for (const sig of ['SIGTERM', 'SIGINT']) process.on(sig, () => {
  stopping = true;
  for (const ws of sockets) ws.close();
  setTimeout(() => process.exit(0), 500).unref();
});
