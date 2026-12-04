import {readFile,writeFile} from 'node:fs/promises';
const runtime=JSON.parse(await readFile(new URL('./fleet/runtime.json',import.meta.url)));
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const api=(v,path)=>`http://127.0.0.1:${v.ui_port}/api/${path}`;
async function state(v){const r=await fetch(api(v,'state'));if(!r.ok)throw new Error(`State ${v.name}: ${r.status}`);return r.json();}
async function command(v,action,params={}){
  const r=await fetch(api(v,'command'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action,params})});
  const d=await r.json();if(!r.ok)throw new Error(`${v.name} ${action}: ${d.error}`);
}
async function wait(v,predicate,label,timeout=90000){
  const end=Date.now()+timeout;
  while(Date.now()<end){const d=await state(v);if(!d.backend?.connected||!d.state?.payload?.freshness?.HEARTBEAT?.fresh)throw new Error(`${v.name}: stale telemetry`);if(predicate(d))return d;await sleep(500);}
  throw new Error(`${v.name}: timeout ${label}`);
}
const results=[];
for(const v of runtime.vehicles){const d=await state(v);if(d.config.device_id!==v.device_id||d.config.sitl_system_id!==v.sysid||d.state?.payload?.armed!==false)throw new Error(`${v.name}: unexpected identity or armed`);}
if(process.argv.includes('--flight')){
  for(const v of runtime.vehicles){
    const started=Date.now();let tookOff=false;
    try{
      console.log(`${v.name}: arming through its relay connection`);
      await command(v,'arm');await wait(v,d=>d.state.payload.armed===true,'arm',25000);
      await command(v,'takeoff',{altitude_m:3});
      const airborne=await wait(v,d=>d.state.payload.position.relative_alt_m>=2.6,'takeoff');tookOff=true;
      await sleep(2500);
      const others=await Promise.all(runtime.vehicles.filter(x=>x.name!==v.name).map(async x=>({name:x.name,state:await state(x)})));
      for(const x of others)if(x.state.state.payload.armed!==false||x.state.state.payload.position.relative_alt_m>.6)throw new Error(`Cross-vehicle actuation observed: ${x.name}`);
      await command(v,'land');await wait(v,d=>d.state.payload.armed===false&&d.state.payload.position.relative_alt_m<.5,'land',90000);
      const result={name:v.name,device_id:v.device_id,passed:true,peak_sample_altitude_m:airborne.state.payload.position.relative_alt_m,other_vehicles_stayed_disarmed:true,seconds:(Date.now()-started)/1000};
      results.push(result);console.log(JSON.stringify(result));
    }catch(error){
      // Return this simulated vehicle to ground on every failed flight check.
      const current=await state(v).catch(()=>null);
      if(current?.state?.payload?.armed){await command(v,'land').catch(()=>{});await wait(v,d=>d.state.payload.armed===false,'cleanup landing',90000).catch(()=>{});}
      results.push({name:v.name,passed:false,error:error.message,tookOff});
      await writeFile(new URL('./fleet/flight-validation.json',import.meta.url),JSON.stringify({time:new Date().toISOString(),results},null,2));
      throw error;
    }
  }
}
const final=await Promise.all(runtime.vehicles.map(async v=>{const d=await state(v);return {name:v.name,device_id:v.device_id,sysid:v.sysid,armed:d.state.payload.armed,position:d.state.payload.position,connected:d.backend.connected,relay_connected:d.relay.connected};}));
const result={time:new Date().toISOString(),results,final};
await writeFile(new URL('./fleet/flight-validation.json',import.meta.url),JSON.stringify(result,null,2));
console.log(JSON.stringify(result,null,2));
