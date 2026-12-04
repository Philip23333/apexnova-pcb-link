import assert from 'node:assert/strict';
import test from 'node:test';
import {MissionFinish,FINISH_SENDER} from '../src/mission-finish.js';
import {MissionBridge} from '../src/mission-bridge.js';

const start=action=>({name:'COMMAND_LONG',sysid:255,compid:190,payload:{command:44062,param1:0,param2:0,param3:action}});
const waypoint={seq:2,command:16,frame:6,x:310000000,y:1210000000,z:10};
function fixture(action=0){
  let now=100;const sent=[],started=[],failed=[];
  const f=new MissionFinish({now:()=>now,send:(name,payload)=>sent.push({name,payload}),start:(...args)=>started.push(args),fail:(...args)=>failed.push(args)});
  const receive=(name,payload={},target={target_system:FINISH_SENDER.sysid,target_component:FINISH_SENDER.compid})=>f.ingest({name,payload:{...payload,...target}});
  f.begin(start(action),2);
  return {f,sent,started,failed,receive,advance:ms=>now+=ms};
}
function prepare(v,oldTail=false){
  v.receive('MISSION_COUNT',{count:oldTail?4:3});
  v.receive('MISSION_ITEM_INT',oldTail?{...waypoint,seq:3,command:20}:waypoint);
  if(oldTail)v.receive('MISSION_ITEM_INT',waypoint);
  assert.equal(v.sent.at(-1).name,'MISSION_WRITE_PARTIAL_LIST');
  assert.equal(v.sent.at(-1).payload.start_index,3);
  v.receive('MISSION_REQUEST_INT',{seq:3});
  return v.sent.at(-1).payload;
}
for(const action of [0,1,2])for(const replace of [false,true]){
  test(`finish action ${action} ${replace?'replaces':'appends'} the native tail and starts only after readback`,()=>{
    const v=fixture(action),tail=prepare(v,replace);
    assert.equal(tail.command,[17,20,21][action]);
    if(action)assert.equal(tail.param4,0,'ArduPilot rejects NaN yaw for RTL and land');
    assert.equal(tail.x,waypoint.x);assert.equal(tail.z,action===2?0:waypoint.z);
    assert.equal(v.started.length,0);
    v.receive('MISSION_ACK',{type:0});
    assert.equal(v.sent.at(-1).name,'MISSION_REQUEST_INT');assert.equal(v.started.length,0);
    v.receive('MISSION_ITEM_INT',tail);
    assert.equal(v.started.length,1);assert.equal(v.started[0][0].payload.command,44062);
    assert.deepEqual(v.started[0].slice(1),[3,2]);assert.equal(v.failed.length,0);
    v.receive('MISSION_ITEM_INT',tail);assert.equal(v.started.length,1);
  });
}
test('foreign mission targets cannot advance the finish write',()=>{
  const v=fixture();
  for(const target of [{target_system:255,target_component:190},{target_system:253,target_component:193}]){
    assert.equal(v.receive('MISSION_COUNT',{count:3},target),false);
  }
  assert.equal(v.sent.length,1);assert.equal(v.f.status().phase,'count');
});
test('rejects changed missions, native failures and mismatched readback without starting',()=>{
  for(const kind of ['count','denied','readback']){
    const v=fixture();
    if(kind==='count'){v.receive('MISSION_COUNT',{count:4});v.receive('MISSION_ITEM_INT',{...waypoint,seq:3});}
    else {const tail=prepare(v);v.receive('MISSION_ACK',{type:kind==='denied'?1:0});if(kind==='readback')v.receive('MISSION_ITEM_INT',{...tail,z:tail.z+1});}
    assert.equal(v.started.length,0);assert.equal(v.failed.length,1);assert.equal(v.f.active,false);
  }
});
test('timeout and manual cancellation quarantine late write replies and never start',()=>{
  for(const cancel of [false,true]){
    const v=fixture(),tail=prepare(v);
    if(cancel)v.f.cancel();else {v.advance(6000);v.f.tick();}
    v.f.tick();v.f.cancel();
    v.receive('MISSION_ACK',{type:0});v.receive('MISSION_ITEM_INT',tail);
    assert.equal(v.started.length,0);assert.equal(v.failed.length,1);assert.equal(v.f.active,true);
    assert.equal(v.f.status().expired,true);
  }
});
test('mission readback hides native Home and finish tail, including after reset',()=>{
  for(const command of [16,17,20,21]){
    const b=new MissionBridge();
    b.down({name:'MISSION_REQUEST_LIST',sysid:255,compid:190,payload:{mission_type:0}},{});
    const count=b.up({name:'MISSION_COUNT',payload:{count:4,target_system:255,target_component:190}});
    assert.equal(count.messages.length,0);assert.equal(count.internal[0].payload.seq,3);
    const result=b.up({name:'MISSION_ITEM_INT',payload:{...waypoint,seq:3,command,target_system:253,target_component:193}});
    assert.equal(result.messages[0].payload.count,command===16?3:2);
    assert.equal(result.messages[0].payload.target_system,255);
    assert.equal(b.up({name:'MISSION_ITEM_INT',payload:{seq:0,command:16}}).messages.length,0);
    const business=b.up({name:'MISSION_ITEM_INT',payload:waypoint});
    assert.equal(business.messages[0].payload.seq,1);
    if(command!==16){
      assert.equal(b.up({name:'MISSION_ITEM_INT',payload:{...waypoint,seq:3,command}}).messages.length,0);
      const current=b.up({name:'MISSION_CURRENT',payload:{seq:3,total:3}}).messages[0].payload;
      assert.equal(current.seq,65535);assert.equal(current.total,2);
    }
    b.reset();assert.equal(b.terminalSequence,null);
  }
});

test('VKFly example round trips via native navigation and supplies the sole camera plan',()=>{
  const bridge=new MissionBridge();
  const float=hex=>Buffer.from(hex,'hex').readFloatLE();
  const waypoint=(seq,param2)=>({...{seq,command:44010,frame:6,x:310000000+seq*1800,y:1210000000,z:10,autocontinue:1},
    param1:float('03000000'),param2:float(param2),param3:float('012d3200'),param4:float('02000000')});
  const items=[waypoint(0,'01030200'),waypoint(1,'01010000')];
  const sender={sysid:255,compid:190};
  const target={target_system:255,target_component:190};
  const native=[];
  const upload=bridge.down({...sender,name:'MISSION_COUNT',payload:{count:2}},{HOME_POSITION:{latitude:1,longitude:2,altitude:0}});
  assert.equal(upload.forward[0].payload.count,3);
  for(const item of items){
    const message=bridge.down({...sender,name:'MISSION_ITEM_INT',payload:item},{}).forward[0].payload;
    assert.equal(message.command,16);assert.equal(message.seq,item.seq+1);assert.equal(message.param1,3);
    assert.equal(message.param2,0);
    native.push(message);
  }
  bridge.up({name:'MISSION_ACK',payload:{type:0}});
  bridge.down({...sender,name:'MISSION_REQUEST_LIST',payload:{}},{});
  bridge.up({name:'MISSION_COUNT',payload:{...target,count:3}});
  bridge.up({name:'MISSION_ITEM_INT',payload:{...native[1],target_system:253,target_component:193}});
  for(const [seq,item] of native.entries()){
    const read=bridge.up({name:'MISSION_ITEM_INT',payload:{...item,frame:3,param4:0,...target}}).messages[0].payload;
    for(const field of ['seq','command','param1','param2','param3','param4'])assert.equal(read[field],items[seq][field]);
  }
  assert.deepEqual(bridge.cameraPlan,[
    {action:'TAKE_PHOTO',mode:'DISTANCE_XY',interval:2,gimbal:{action:'ANGLE',pitchDeg:45,yawDeg:50}},
    {action:'TAKE_PHOTO',mode:'STOP',interval:0,gimbal:{action:'ANGLE',pitchDeg:45,yawDeg:50}},
  ]);
});
test('new business upload and clear remove the previous finish-tail mapping',()=>{
  const b=new MissionBridge();b.terminalSequence=3;
  const result=b.down({name:'MISSION_COUNT',sysid:255,compid:190,payload:{count:2}}, {HOME_POSITION:{latitude:1,longitude:2,altitude:0}});
  assert.equal(result.forward[0].payload.count,3);assert.equal(b.terminalSequence,null);
  b.up({name:'MISSION_ACK',payload:{type:0}});b.terminalSequence=3;
  b.down({name:'MISSION_CLEAR_ALL',payload:{}},{});b.up({name:'MISSION_ACK',payload:{type:0}});
  assert.equal(b.count,0);assert.equal(b.terminalSequence,null);
});
