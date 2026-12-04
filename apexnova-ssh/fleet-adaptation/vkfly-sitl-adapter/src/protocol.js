import { createVkflyDialect } from '../vendor/mavlink-json-bridge/dialect.js';
import { frameToJson, jsonToFrame, crcExtraLookup } from '../vendor/mavlink-json-bridge/codec.js';
import { MavlinkStreamParser } from '../vendor/mavlink-parser.js';

export const dialect = createVkflyDialect();
export const modes = { 1:'STANDBY', 3:'ATTITUDE', 4:'POSHOLD', 10:'TAKEOFF', 11:'LOITER', 12:'RTL', 15:'CRUISE', 18:'GUIDE', 19:'LAND' };
export function parser(selectedDialect=dialect) { return new MavlinkStreamParser({ getCrcExtra: crcExtraLookup(selectedDialect) }); }
export function decode(frame,selectedDialect=dialect) { return frameToJson(frame, selectedDialect); }
export function encode(name, payload, seq=0, sysid=1, compid=1) {
  return jsonToFrame({ name, payload }, dialect, { seq:seq&255, sysid, compid });
}
export function enumId(name, value) {
  if (typeof value==='string') {
    const found=dialect.enums.get(name)?.byName.get(value);
    if (found===undefined) throw new Error(`Unknown ${name}: ${value}`);
    return found;
  }
  return value;
}
export function validNumber(value, name, min, max) {
  if (typeof value!=='number'||!Number.isFinite(value)||value<min||value>max) throw new Error(`${name} must be ${min}..${max}`);
  return value;
}
export function jsonSafe(value) {
  return JSON.parse(JSON.stringify(value, (_key,v)=>typeof v==='bigint'?Number(v):typeof v==='number'&&!Number.isFinite(v)?null:v));
}

export function commandEnvelope(deviceId, source, command, params={}, requestId=crypto.randomUUID()) {
  const common={target_system:1,target_component:1,confirmation:0,param1:0,param2:0,param3:0,param4:0,param5:0,param6:0,param7:0};
  let name='COMMAND_LONG';
  let payload;
  switch(command) {
    case 'guided': payload={...common,command:176,param1:1,param2:18};break;
    case 'arm': payload={...common,command:400,param1:1};break;
    case 'disarm': payload={...common,command:400,param1:0};break;
    case 'takeoff': payload={...common,command:22,param7:params.altitude_m??10};break;
    case 'goto': name='COMMAND_INT';payload={target_system:1,target_component:1,frame:6,command:192,current:0,autocontinue:0,
      param1:0,param2:0,param3:0,param4:0,x:Math.round(params.latitude*1e7),y:Math.round(params.longitude*1e7),z:params.altitude_m??10};break;
    case 'hover': payload={...common,command:176,param1:1,param2:11};break;
    case 'photo': payload={...common,command:203,param5:1};break;
    case 'rtl': payload={...common,command:20};break;
    case 'land': payload={...common,command:21};break;
    default: throw new Error('Unsupported console action');
  }
  return {action:'instruct',timestamp:Date.now(),data:{id:deviceId,source,payload:{command:`uav.${command}`,request_id:requestId,
    params:{name,sysid:255,compid:190,payload}}}};
}
