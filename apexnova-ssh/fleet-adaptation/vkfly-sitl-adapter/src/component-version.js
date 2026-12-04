// VKFly's vendor version message is provided by the simulation adapter.
// All identity fields deliberately describe the simulator, not physical hardware.
function text16(value){
  const bytes=Buffer.alloc(16);
  bytes.write(value,0,16,'ascii');
  return [...bytes];
}

export function componentVersionMessages(data,config){
  const p=data.payload;
  if(data.name!=='COMMAND_LONG'||p.command!==512||p.param1!==53006)return null;
  const component=p.param2??0;
  const result=!Number.isInteger(component)||component<0||component>65535?2:component===0||component===1?0:3;
  const messages=[{name:'COMMAND_ACK',payload:{command:512,result,progress:0,result_param2:0,
    target_system:data.sysid,target_component:data.compid}}];
  if(result!==0)return messages;
  const serial=`SIM${String(config.device_id??config.sitl_system_id??1).slice(-13)}`;
  messages.push({name:'VK_COMP_VERSION',payload:{comp_id:1,
    hw_ver:text16('SITL-HW-1'),fw_ver:text16('VK-SIM-1.1.1'),SN:text16(serial),
    manufactory:text16('SIMULATION'),model:text16('ArduPilot-SITL'),priv_data:text16('VK-COMPAT-1')}});
  return messages;
}
