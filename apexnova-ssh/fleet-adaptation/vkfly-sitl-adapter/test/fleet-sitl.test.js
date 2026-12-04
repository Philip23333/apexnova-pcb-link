import assert from 'node:assert/strict';
import test from 'node:test';
import net from 'node:net';
import {once} from 'node:events';
import {SitlBackend} from '../src/sitl.js';
import {encode,parser,decode} from '../src/protocol.js';

test('independent SITL sockets filter other vehicles and translate targets',async()=>{
  const heartbeat={type:2,autopilot:3,base_mode:81,custom_mode:0,system_status:3,mavlink_version:3};
  const servers=[];const backends=[];
  try{
    for(const id of [1,2,3]){
      const server=net.createServer();server.listen(0,'127.0.0.1');await once(server,'listening');servers.push(server);
      const accepted=once(server,'connection');
      const backend=new SitlBackend({sitl_host:'127.0.0.1',sitl_port:server.address().port,sitl_system_id:id});backends.push(backend);
      const reports=[];backend.on('message',d=>reports.push(d));backend.start();
      const [socket]=await accepted;const received=[];const stream=parser();socket.on('data',bytes=>{for(const frame of stream.push(bytes))received.push(decode(frame));});
      socket.write(encode('HEARTBEAT',heartbeat,0,id===3?2:3,1));
      await new Promise(resolve=>setTimeout(resolve,25));assert.equal(backend.connected,false,'foreign system must not connect');
      const ready=once(backend,'ready');socket.write(encode('HEARTBEAT',heartbeat,1,id,1));await ready;
      assert.equal(reports[0].sysid,1,'relay remains per-device virtual system 1');
      backend.command({name:'PARAM_REQUEST_LIST',sysid:255,compid:190,payload:{target_system:1,target_component:1}});
      backend.command({name:'PARAM_REQUEST_LIST',sysid:255,compid:190,payload:{target_system:42,target_component:1}});
      backend.write('MISSION_ITEM_INT',{target_system:1,target_component:1,seq:0,frame:0,command:16,current:0,autocontinue:1,param1:0,param2:0,param3:0,param4:NaN,x:0,y:0,z:0,mission_type:0},255,190);
      await new Promise(resolve=>setTimeout(resolve,40));
      const params=received.filter(d=>d.name==='PARAM_REQUEST_LIST');assert.equal(params.length,1);assert.equal(params[0].payload.target_system,id);
      const mission=received.find(d=>d.name==='MISSION_ITEM_INT');assert.equal(mission.payload.target_system,id);
      assert.ok(received.filter(d=>d.payload.target_system!==undefined).every(d=>d.payload.target_system===id));
      backend.stop();socket.destroy();
    }
  }finally{
    for(const b of backends)b.stop();
    await Promise.all(servers.map(s=>new Promise(resolve=>s.close(resolve))));
  }
});

test('ACK keeps the GCS target while relaying as this device',()=>{
  const b=new SitlBackend({sitl_system_id:3,sitl_host:'127.0.0.1',sitl_port:5782});const reports=[];b.on('message',d=>reports.push(d));
  b.connected=true;b.pending.set(20,{original:44063,originalPayload:{command:44063},translated:{command:20},sysid:255,compid:190,at:Date.now()});
  b.ingest({name:'COMMAND_ACK',sysid:1,compid:1,payload:{command:20,result:0,target_system:255,target_component:190}});
  assert.equal(reports[0].payload.target_system,255);assert.equal(reports[0].payload.command,44063);assert.equal(reports[0].sysid,1);
});

test('native heartbeat arm bit drives VKFly motor state without changing native feedback',()=>{
  const b=new SitlBackend({sitl_system_id:3});b.connected=true;
  const reports=[];b.on('message',m=>reports.push(decode(parser().push(encode(m.name,m.payload))[0])));
  for(const [base_mode,system_status,expected] of [[89,3,3],[217,3,4],[217,4,4],[89,4,3],[89,3,3]]){
    const native={type:2,autopilot:3,base_mode,custom_mode:4,system_status,mavlink_version:3};
    b.ingest({name:'HEARTBEAT',sysid:3,compid:1,payload:native});
    const wire=reports.at(-1).payload;
    assert.equal(wire.system_status,expected,'VKFly motor state must follow the native arm bit');
    assert.equal(wire.custom_mode,18);assert.equal(wire.autopilot,30);
    assert.equal(wire.base_mode,base_mode);
    assert.deepEqual(b.cache.HEARTBEAT,native);
    assert.deepEqual(b.compatibility.fresh('HEARTBEAT'),native);
    assert.equal(native.system_status,system_status,'native input must remain unchanged');
  }
});

test('heartbeat translation preserves initialization, fault and shutdown states',()=>{
  const b=new SitlBackend({sitl_system_id:1});b.connected=true;
  const reports=[];b.on('message',m=>reports.push(m));
  for(const system_status of [0,1,2,5,6,7,8])for(const base_mode of [89,217]){
    b.ingest({name:'HEARTBEAT',payload:{autopilot:3,base_mode,custom_mode:4,system_status}});
    assert.equal(reports.at(-1).payload.system_status,system_status);
  }
});
