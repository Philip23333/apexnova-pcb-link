import {readFile} from 'node:fs/promises';
import {WebSocket} from 'ws';
import {randomUUID} from 'node:crypto';
const runtime=JSON.parse(await readFile(new URL('./fleet/runtime.json',import.meta.url)));
const config=JSON.parse(await readFile(new URL('./config.json',import.meta.url)));
const source='fleet-video-check-'+randomUUID();
const ws=new WebSocket(`ws://${config.relay_host}:${config.relay_port}/`);
await new Promise((resolve,reject)=>{const timeout=setTimeout(()=>reject(new Error('Registration timeout')),10000);ws.on('open',()=>ws.send(JSON.stringify({action:'register',timestamp:Date.now(),data:{type:'os',os_id:source}})));ws.on('error',reject);ws.on('message',raw=>{const d=JSON.parse(String(raw));if(d.action==='register_response'){clearTimeout(timeout);d.data?.code===0?resolve():reject(new Error('Registration rejected'));}});});
function demand(v,enabled){ws.send(JSON.stringify({action:'instruct',timestamp:Date.now(),data:{id:v.device_id+'-video',source,payload:{command:'websocket',name:'GimbalCamera',enabled}}}));}
const heartbeat=setInterval(()=>{if(ws.readyState===WebSocket.OPEN)ws.send(JSON.stringify({action:'heartbeat',timestamp:Date.now(),data:{}}));},15000);
try{
  for(const v of runtime.vehicles)demand(v,true);
  console.log('All configured video channels requested for 60 seconds');
  await new Promise(resolve=>setTimeout(resolve,60000));
}finally{
  clearInterval(heartbeat);
  for(const v of runtime.vehicles)demand(v,false);
  await new Promise(resolve=>setTimeout(resolve,2000));ws.close();
}
