import assert from 'node:assert/strict';
import test from 'node:test';
import net from 'node:net';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';
import {SitlBackend} from '../src/sitl.js';
import {SitlCompatibility} from '../src/sitl-compatibility.js';
import {encode,parser,decode} from '../src/protocol.js';

const command=action=>({name:'COMMAND_LONG',sysid:255,compid:190,payload:{target_system:1,target_component:1,
  command:44062,confirmation:0,param1:0,param2:0,param3:action,param4:0,param5:0,param6:0,param7:0}});
async function until(probe){for(let i=0;i<200;i++){if(probe())return;await delay(10);}assert.fail('Native mission exchange timed out');}
for(const action of [0,1])test(`native socket writes and verifies finish=${action} before command 300, then returns ACK 44062`,async()=>{
  const server=net.createServer();server.listen(0,'127.0.0.1');await once(server,'listening');
  const b=new SitlBackend({sitl_host:'127.0.0.1',sitl_port:server.address().port,sitl_system_id:2});
  let socket,tail,verifyRequested=false;const received=[],reports=[];let seq=0;
  const send=(name,payload)=>socket.write(encode(name,payload,seq++,2,1));
  const waypoint={seq:2,frame:6,command:16,x:310000000,y:1210000000,z:10,param4:0};
  try{
    b.on('message',m=>reports.push(m));const accepted=once(server,'connection');b.start();[socket]=await accepted;
    const stream=parser();socket.on('data',bytes=>{for(const frame of stream.push(bytes)){
      const d=decode(frame),p=d.payload;received.push(d);
      const target={target_system:d.sysid,target_component:d.compid};
      if(d.name==='MISSION_REQUEST_LIST')send('MISSION_COUNT',{...target,count:3,mission_type:0});
      else if(d.name==='MISSION_REQUEST_INT'&&p.seq===2)send('MISSION_ITEM_INT',{...waypoint,...target});
      else if(d.name==='MISSION_WRITE_PARTIAL_LIST')send('MISSION_REQUEST_INT',{...target,seq:3});
      else if(d.name==='MISSION_ITEM_INT'){tail=p;send('MISSION_ACK',{...target,type:0});}
      else if(d.name==='MISSION_REQUEST_INT'&&p.seq===3)verifyRequested=true;
    }});
    const ready=once(b,'ready');send('HEARTBEAT',{type:2,autopilot:3,base_mode:209,custom_mode:4,system_status:4,mavlink_version:3});await ready;
    b.missions.count=2;b.command(command(action));await until(()=>verifyRequested);
    assert.equal(tail.command,action?20:17);assert.equal(tail.seq,3);
    assert.equal(received.filter(d=>d.name==='COMMAND_LONG'&&d.payload.command===300).length,0);
    assert.equal(reports.filter(d=>d.name.startsWith('MISSION_')).length,0,'private finish exchanges stay private');
    send('MISSION_ITEM_INT',{...tail,target_system:253,target_component:192});
    await until(()=>received.some(d=>d.name==='COMMAND_LONG'&&d.payload.command===300));
    const native=received.find(d=>d.name==='COMMAND_LONG'&&d.payload.command===300);
    assert.equal(native.payload.target_system,2);assert.equal(native.payload.param3,0);
    send('COMMAND_ACK',{command:300,result:0,target_system:254,target_component:190});await delay(25);
    assert.equal(reports.filter(d=>d.name==='COMMAND_ACK').length,0);
    send('COMMAND_ACK',{command:300,result:0,target_system:255,target_component:190});
    await until(()=>reports.some(d=>d.name==='COMMAND_ACK'));
    assert.equal(reports.at(-1).payload.command,44062);assert.equal(reports.at(-1).payload.result,0);
    assert.equal(b.compatibility.status().finish_action,action);
  }finally{b.stop();socket?.destroy();await new Promise(resolve=>server.close(resolve));}
});
test('VKFly start rejects invalid parameters, locked state and in-progress mission exchanges',()=>{
  const b=new SitlBackend({sitl_system_id:1}),reports=[],started=[];
  b.connected=true;b.on('message',m=>reports.push(m));b.finish={active:false,begin:(...a)=>started.push(a)};
  b.compatibility.note('HEARTBEAT',{base_mode:128,custom_mode:4});b.missions.count=2;
  for(const payload of [{param1:1},{param1:Infinity},{param1:null},{param2:1},{param3:2}]){
    b.command({...command(0),payload:{...command(0).payload,...payload}});assert.equal(reports.at(-1).payload.result,3);
  }
  for(const field of ['read','upload','clearPending']){
    b.missions[field]=true;b.command(command(0));assert.equal(reports.at(-1).payload.result,1);b.missions[field]=null;
  }
  b.compatibility.note('HEARTBEAT',{base_mode:0,custom_mode:4});b.command(command(0));assert.equal(reports.at(-1).payload.result,2);
  assert.equal(started.length,0);
  b.compatibility.note('HEARTBEAT',{base_mode:128,custom_mode:4});b.command(command(0));assert.equal(started.length,1);
});
for(const action of [0,1])test(`native finish tail emits the VKFly ${action?'mission RTL':'mission hover'} status`,()=>{
  let now=1000;const c=new SitlCompatibility(()=>now);
  c.accepted(command(action).payload,{command:300},now,3);
  const position=()=>{c.note('HEARTBEAT',{base_mode:128,custom_mode:3});c.note('GLOBAL_POSITION_INT',{time_boot_ms:now,relative_alt:10000,vx:0,vy:0,vz:0,lat:310000000,lon:1210000000});};
  c.note('MISSION_CURRENT',{seq:1,mission_state:3});position();assert.equal(c.vkMode(3),15);
  c.note('MISSION_CURRENT',{seq:3,mission_state:3});position();now+=1000;position();
  assert.equal(c.vkMode(3),action?12:11);
  assert.equal(action?c.fmu().rtl_reason:c.fmu().loiter_reason,action?13:3);
  c.accepted({command:20},{command:20},now);c.note('HEARTBEAT',{base_mode:128,custom_mode:6});
  assert.equal(c.fmu().rtl_reason,1,'manual return keeps its own cause');
});
