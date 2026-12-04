import assert from 'node:assert/strict';
import test from 'node:test';
import {SitlBackend} from '../src/sitl.js';
import {componentVersionMessages} from '../src/component-version.js';
import {encode,parser,decode} from '../src/protocol.js';

const request=(component=1,overrides={})=>({name:'COMMAND_LONG',sysid:255,compid:190,
  payload:{target_system:1,target_component:1,command:512,param1:53006,param2:component,...overrides}});
const config={device_id:'SIM00000000000000001',sitl_system_id:1};
const text=bytes=>Buffer.from(bytes).toString('ascii').replace(/\0+$/,'');

test('flight-controller and all-component queries emit decodable VKFly version after ACK',()=>{
  for(const component of [0,1]){
    const messages=componentVersionMessages(request(component),config);
    assert.deepEqual(messages.map(m=>m.name),['COMMAND_ACK','VK_COMP_VERSION']);
    const decoded=messages.map(m=>decode(parser().push(encode(m.name,m.payload))[0]));
    assert.equal(decoded[0].payload.result,0);
    assert.equal(decoded[0].payload.target_system,255);
    assert.equal(decoded[0].payload.target_component,190);
    assert.equal(decoded[1].msgid,53006);
    assert.equal(decoded[1].payload.comp_id,1);
    assert.equal(text(decoded[1].payload.manufactory),'SIMULATION');
    assert.equal(text(decoded[1].payload.model),'ArduPilot-SITL');
    assert.equal(text(decoded[1].payload.fw_ver),'VK-SIM-1.1.1');
    for(const key of ['hw_ver','fw_ver','SN','manufactory','model','priv_data'])assert.equal(decoded[1].payload[key].length,16);
  }
});

test('unavailable or invalid components return failure without fabricated version',()=>{
  for(const component of [2,65535,-1,65536,1.5,NaN]){
    const messages=componentVersionMessages(request(component),config);
    assert.equal(messages.length,1);
    assert.equal(messages[0].name,'COMMAND_ACK');
    assert.equal(messages[0].payload.result,[2,65535].includes(component)?3:2);
  }
  assert.equal(componentVersionMessages(request(1,{param1:148}),config),null);
  assert.equal(componentVersionMessages({...request(),name:'COMMAND_INT'},config),null);
});

test('adapter serves version locally, respects connection and target, and keeps native requests',()=>{
  const b=new SitlBackend({...config,sitl_host:'127.0.0.1',sitl_port:5762});
  const reports=[],wire=[];b.on('message',m=>reports.push(m));
  b.write=(...args)=>wire.push(args);
  b.command(request());
  assert.equal(reports.pop().payload.result,1);
  b.connected=true;
  b.command(request(1,{target_system:2}));b.command(request(1,{target_component:2}));
  assert.equal(reports.length,0);
  b.command(request());
  assert.deepEqual(reports.map(m=>m.name),['COMMAND_ACK','VK_COMP_VERSION']);
  assert.ok(reports.every(m=>m.sysid===1&&m.compid===1));
  assert.equal(wire.length,0);assert.equal(b.pending.size,0);
  b.command(request(1,{param1:148}));
  assert.equal(wire.length,1);assert.equal(wire[0][1].param1,148);
  reports.length=0;
  b.command(request());
  assert.equal(reports.length,1);assert.equal(reports[0].payload.result,1);
});

test('virtual system stays 1 while serial identities distinguish simulated vehicles',()=>{
  const serials=[1,2,3].map(id=>{
    const b=new SitlBackend({sitl_system_id:id,device_id:`SIM${String(id).padStart(17,'0')}`});
    b.connected=true;const reports=[];b.on('message',m=>reports.push(m));b.command(request());
    assert.ok(reports.every(m=>m.sysid===1));
    return text(reports[1].payload.SN);
  });
  assert.equal(new Set(serials).size,3);
});
