import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';
import { createWriteStream, createReadStream, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join, resolve } from 'node:path';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { WebSocketServer, WebSocket } from 'ws';
import { UavStateCache } from '../vendor/mavlink-json-bridge/uav-state.js';
import { commandEnvelope, decode, encode, parser, jsonSafe, validNumber } from './protocol.js';
import { SimDrone } from './model.js';
import { SitlBackend } from './sitl.js';
import { RelayLink } from './relay.js';
import { UavCommandTracker } from './command-tracker.js';
import { UavExecutionTracker } from './execution-tracker.js';

const root=dirname(dirname(fileURLToPath(import.meta.url)));
const localRelayAvailable=existsSync(join(root,'../server/server.js'));
const RELAY_TELEMETRY_INTERVAL_MS=2000;
const periodicRelayReports=new Set([
  'HEARTBEAT','GLOBAL_POSITION_INT','ATTITUDE','SYS_STATUS','VFR_HUD','LOCAL_POSITION_NED',
  'SCALED_IMU','SCALED_IMU2','VIBRATION','MISSION_CURRENT','HOME_POSITION','EXTENDED_SYS_STATE',
  'NAV_CONTROLLER_OUTPUT','SYSTEM_TIME','POSITION_TARGET_GLOBAL_INT','GPS_INPUT','VKINS_STATUS','VKFMU_STATUS',
]);
export async function createSimulator({config:override={},port}={}) {
  const defaults=JSON.parse(await readFile(join(root,'config.json'),'utf8'));
  let config={...defaults,...override,home:{...defaults.home,...override.home},flight:{...defaults.flight,...override.flight}};
  const link=new RelayLink();let backend;let cache=new UavStateCache();let seq=0;let eventId=0;let localRelay=null;let closed=false;
  const events=[];const counts={uplink:0,relay_tx:0,downlink:0,control_rx:0,control_tx:0};
  const pendingReports=new Map();
  const sockets=new Set();
  await mkdir(join(root,'logs'),{recursive:true});
  const logPath=join(root,'logs',`session-${config.device_id}-${Date.now()}-${process.pid}.jsonl`);
  const log=createWriteStream(logPath,{flags:'a'});log.on('error',error=>console.error('Event log:',error.message));
  let logBlocked=false;
  log.on('drain',()=>{logBlocked=false;});
  function publish(data){const text=JSON.stringify(jsonSafe(data));for(const ws of sockets){if(ws.readyState===WebSocket.OPEN&&ws.bufferedAmount<1024*1024)ws.send(text);else if(ws.bufferedAmount>=1024*1024)ws.terminate();}}
  function record(event){
    const item=jsonSafe({id:++eventId,time:Date.now(),...event});events.push(item);if(events.length>1500)events.shift();
    if(counts[event.direction]!==undefined)counts[event.direction]++;
    if(!logBlocked)logBlocked=!log.write(JSON.stringify(item)+'\n');
    publish({type:'event',event:item});return item;
  }
  const localFlight={};let localSequence=0;
  const execution=(pending,result)=>record({direction:'execution',name:result.state.toUpperCase(),payload:{local_request_id:pending.parsed.requestId,command:pending.execution?.message?.payload?.command??pending.commandId,...result}});
  const localExecutions=new UavExecutionTracker({onUpdate:execution});
  const localRequests=new UavCommandTracker({onFailure:(pending,error)=>execution(pending,{state:'failed',reason:error,completion_observed:false}),onProgress:(pending,data)=>execution(pending,{state:'in_progress',progress:data.payload.progress,completion_observed:false})});
  function snapshot(){return jsonSafe({simulation:true,version:'1.1.1',config,relay:link.status(),backend:backend?.status(),state:cache.build(),live:cache.liveFrame(),counts,log_file:logPath,local_relay_running:localRelay!==null,local_relay_available:localRelayAvailable});}
  function useBackend(name){
    localRequests.dropUav(localFlight);localExecutions.dropUav(localFlight);
    pendingReports.clear();
    backend?.stop();config.backend=name;cache=new UavStateCache();cache.noteDeviceId(config.device_id);
    backend=name==='sitl'?new SitlBackend(config):new SimDrone(config);
    backend.on('message',message=>{
      try{
        const periodic=name==='sitl'&&periodicRelayReports.has(message.name);
        const bytes=encode(message.name,message.payload,periodic?0:seq++);
        // Keep wire rounding and full-rate feedback for local consumers.
        const stream=parser();const frame=stream.push(bytes)[0];const data=decode(frame);
        localExecutions.note(localFlight,data);
        const pending=localRequests.take(localFlight,data);
        if(data.name==='COMMAND_ACK'){
          if(pending){if(data.payload.result===0){if(!localExecutions.accept(localFlight,pending,data))execution(pending,{state:'accepted',completion_observed:false});}else execution(pending,{state:'failed',ack_result:data.payload.result,completion_observed:false});}
        }
        cache.noteReport(data);
        if(periodic&&link.connected)pendingReports.set(data.name,{message,at:performance.now()});
        const sent=!periodic&&link.send(bytes);
        record({direction:'uplink',name:data.name,payload:data,sent,bytes:bytes.length});
      }catch(error){record({direction:'system',name:'ENCODE_ERROR',payload:{message:error.message}});}
    });
    backend.on('warning',message=>record({direction:'system',name:'WARNING',payload:{message}}));
    backend.on('wire',message=>record({direction:'sitl_tx',name:message.name,payload:message}));
    backend.on('native',message=>record({direction:'sitl_rx',name:message.name,payload:message}));
    backend.on('waypoint',payload=>record({direction:'camera',name:'WAYPOINT_REACHED',payload}));
    let readyCount=0;backend.on('ready',()=>{if(++readyCount>1){localRequests.dropUav(localFlight);localExecutions.dropUav(localFlight);if(link.desired)link.connect({...link.options});}});
    backend.on('photo',image=>record({direction:'photo',name:'SIMULATED_PHOTO',payload:image}));
    backend.start();
  }
  useBackend(config.backend);
  link.on('event',record);link.on('warning',message=>record({direction:'system',name:'LINK_WARNING',payload:{message}}));
  link.on('status',()=>{
    if(!link.connected)pendingReports.clear();
    publish({type:'state',state:snapshot()});
  });
  link.on('command',data=>{
    if((['COMMAND_LONG','COMMAND_INT'].includes(data.name)||data.name.startsWith('MISSION_'))&&(!data.payload.target_system||data.payload.target_system===1)&&(!data.payload.target_component||data.payload.target_component===1)){
      let pending;try{pending=localRequests.reserve(localFlight,localFlight,{requestId:`local-${++localSequence}`,source:'local-evidence'},data);localExecutions.prepare(localFlight,pending,data);}
      catch(error){if(pending)localRequests.discard(pending);record({direction:'system',name:'EVIDENCE_WARNING',payload:{message:error.message}});}
    }
    try{backend.command(data);}catch(error){record({direction:'system',name:'COMMAND_ERROR',payload:{message:error.message}});}
  });
  const statusTimer=setInterval(()=>publish({type:'state',state:snapshot()}),500);
  const relayTelemetryTimer=setInterval(()=>{
    const now=performance.now();
    for(const {message,at} of pendingReports.values()){
      if(!link.connected||now-at>RELAY_TELEMETRY_INTERVAL_MS)continue;
      try{
        const bytes=encode(message.name,message.payload,seq++);
        const data=decode(parser().push(bytes)[0]);
        const sent=link.send(bytes);
        record({direction:'relay_tx',name:data.name,payload:data,sent,bytes:bytes.length});
      }catch(error){record({direction:'system',name:'ENCODE_ERROR',payload:{message:error.message}});}
    }
    pendingReports.clear();
  },RELAY_TELEMETRY_INTERVAL_MS);
  async function connect(options){
    const host=String(options.host??config.relay_host).trim();const targetPort=Number(options.port??config.relay_port);const id=String(options.device_id??config.device_id).trim();
    if(!/^[a-zA-Z0-9.:-]+$/.test(host)||host.length>253)throw new Error('请输入域名或 IP，不带 ws:// 和路径');
    validNumber(targetPort,'port',1,65535);
    if(!Number.isInteger(targetPort)||!id||id.length>128)throw new Error('设备 ID 或端口无效');
    const selected=options.backend??config.backend;
    if(selected!=='sitl')throw new Error('此接入版本仅使用真实 ArduPilot SITL 后端');
    const change=selected!==config.backend;
    if(change&&cache.build()?.payload?.armed)throw new Error('先降落并上锁，再切换仿真后端');
    config={...config,relay_host:host,relay_port:targetPort,device_id:id};cache.noteDeviceId(id);
    link.disconnect();if(change||(selected==='sitl'&&!backend.connected))useBackend(selected);
    link.connect({host,port:targetPort,deviceId:id});record({direction:'system',name:'CONNECT',payload:{host,port:targetPort,device_id:id,backend:selected}});
  }
  async function demo(options={}){
    if(!localRelayAvailable)throw new Error('此转接包不附带中继程序，请填写现有中继的域名和端口后连接');
    if(localRelay===null){
      const child=spawn(process.execPath,[join(root,'../server/server.js')],{cwd:join(root,'../server'),env:{...process.env,HOST:'127.0.0.1',PORT:'0'},stdio:['ignore','pipe','pipe'],windowsHide:true});
      localRelay=child;
      child.once('exit',()=>{if(localRelay===child)localRelay=null;});
      const localPort=await new Promise((resolve,reject)=>{
        let output='';const timer=setTimeout(()=>finish(new Error('本地中继启动超时：'+output.slice(-500))),8000);
        const onData=data=>{output+=data.toString();const m=/running at ws:\/\/0\.0\.0\.0:(\d+)/.exec(output);if(m)finish(null,Number(m[1]));};
        const onError=error=>finish(error);const onExit=()=>finish(new Error('本地中继退出：'+output.slice(-500)));
        const finish=(error,value)=>{clearTimeout(timer);child.stdout.off('data',onData);child.stderr.off('data',onData);child.off('error',onError);child.off('exit',onExit);if(error){child.kill();reject(error);}else resolve(value);};
        child.stdout.on('data',onData);child.stderr.on('data',onData);child.once('error',onError);child.once('exit',onExit);
      });
      child.localPort=localPort;child.stdout.on('data',()=>{});child.stderr.on('data',()=>{});
    }
    await connect({host:'127.0.0.1',port:localRelay.localPort,device_id:config.device_id,backend:options.backend??config.backend});
  }
  async function body(req){let data='';for await(const chunk of req){data+=chunk;if(Buffer.byteLength(data)>65536)throw new Error('JSON 消息超过 64 KiB');}return JSON.parse(data||'{}');}
  function json(res,code,data){res.writeHead(code,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'});res.end(JSON.stringify(jsonSafe(data)));}
  const server=createServer(async(req,res)=>{
    try{
      const url=new URL(req.url,'http://127.0.0.1');
      if(req.headers.host!==`127.0.0.1:${server.address().port}`&&req.headers.host!==`localhost:${server.address().port}`){json(res,403,{error:'Local host required'});return;}
      if(req.method==='GET'&&url.pathname==='/api/state'){json(res,200,snapshot());return;}
      if(req.method==='GET'&&url.pathname==='/api/camera-mission'){
        json(res,200,backend.missions?.cameraPlan??null);return;
      }
      if(req.method==='GET'&&url.pathname==='/api/events') {json(res,200,events);return;}
      if(req.method==='GET'&&url.pathname==='/api/export') {
        await new Promise((resolve,reject)=>log.write('',error=>error?reject(error):resolve()));
        res.writeHead(200,{'Content-Type':'application/x-ndjson','Content-Disposition':'attachment; filename="uav-events.jsonl"'});
        const stream=createReadStream(logPath);stream.on('error',()=>res.destroy());res.on('close',()=>stream.destroy());stream.pipe(res);return;
      }
      if(req.method==='POST'&&url.pathname.startsWith('/api/')){
        if(req.headers.origin&&!([`http://127.0.0.1:${server.address().port}`,`http://localhost:${server.address().port}`].includes(req.headers.origin))){json(res,403,{error:'Local origin required'});return;}
        const value=await body(req);
        if(url.pathname==='/api/camera-capture'&&backend.missions){
          backend.emitMessage('CAMERA_IMAGE_CAPTURED',value);
          json(res,200,{ok:true});return;
        }
        if(url.pathname==='/api/connect')await connect(value);
        else if(url.pathname==='/api/disconnect')link.disconnect();
        else if(url.pathname==='/api/shutdown'){json(res,200,{ok:true});setImmediate(()=>close());return;}
        else if(url.pathname==='/api/demo')await demo(value);
        else if(url.pathname==='/api/command'){
          if(!link.monitorRegistered)throw new Error('等待中继观察端注册成功后再发指令');
          const envelope=value.envelope??commandEnvelope(config.device_id,link.monitorId,value.action,value.params);
          if(!['instruct','mavlink'].includes(envelope?.action))throw new Error('仅支持 instruct 或 mavlink 外层');
          const target=envelope.action==='instruct'?envelope.data?.id:envelope.data?.device_id;
          if(target!==config.device_id)throw new Error('测试指令的设备 ID 必须是当前仿真设备');
          if(envelope.action==='instruct')envelope.data.source=link.monitorId;
          link.control(envelope);
        }else {json(res,404,{error:'Not found'});return;}
        json(res,200,{ok:true,state:snapshot()});return;
      }
      const files={'/':'index.html','/app.js':'app.js','/style.css':'style.css'};
      if(req.method==='GET'&&files[url.pathname]){
        const file=files[url.pathname];const text=await readFile(join(root,'public',file));res.writeHead(200,{'Content-Type':file.endsWith('.js')?'text/javascript; charset=utf-8':file.endsWith('.css')?'text/css; charset=utf-8':'text/html; charset=utf-8','Cache-Control':'no-cache'});res.end(text);return;
      }
      json(res,404,{error:'Not found'});
    }catch(error){json(res,400,{error:error.message});}
  });
  const wss=new WebSocketServer({noServer:true,maxPayload:65536});
  server.on('upgrade',(req,socket,head)=>{
    const allowedHost=[`127.0.0.1:${server.address().port}`,`localhost:${server.address().port}`].includes(req.headers.host);
    const allowedOrigin=!req.headers.origin||[`http://127.0.0.1:${server.address().port}`,`http://localhost:${server.address().port}`].includes(req.headers.origin);
    if(req.url!=='/events'||!allowedHost||!allowedOrigin){socket.destroy();return;}
    wss.handleUpgrade(req,socket,head,ws=>{sockets.add(ws);ws.on('error',()=>{});ws.on('close',()=>sockets.delete(ws));ws.send(JSON.stringify({type:'init',state:snapshot(),events:events.slice(-200)}));});
  });
  server.listen(port??config.ui_port,'127.0.0.1');await once(server,'listening');
  record({direction:'system',name:'READY',payload:{ui:`http://127.0.0.1:${server.address().port}`,simulation:true}});
  async function close(){if(closed)return;closed=true;clearInterval(statusTimer);clearInterval(relayTelemetryTimer);link.disconnect();backend.stop();localRequests.close();localExecutions.close();for(const ws of sockets)ws.terminate();wss.close();localRelay?.kill();log.end();await new Promise(resolve=>server.close(resolve));}
  return {server,link,get backend(){return backend;},get config(){return config;},snapshot,events,connect,demo,close,url:`http://127.0.0.1:${server.address().port}`};
}
if(process.argv[1]&&fileURLToPath(import.meta.url)===resolve(process.argv[1])){
  const app=await createSimulator({port:process.env.SIM_UI_PORT?Number(process.env.SIM_UI_PORT):undefined});
  console.log(`UAV Simulator ready: ${app.url}`);
  for(const signal of ['SIGINT','SIGTERM'])process.once(signal,async()=>{await app.close();process.exit(0);});
}
