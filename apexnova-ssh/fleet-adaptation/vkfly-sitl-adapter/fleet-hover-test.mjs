import {readFile,writeFile} from 'node:fs/promises';
const runtime=JSON.parse(await readFile(new URL('./fleet/runtime.json',import.meta.url)));
const heights={small:5,medium:10,large:15};
const vehicles=runtime.vehicles;
if(vehicles.length!==3||vehicles.some(v=>!Object.hasOwn(heights,v.name)))throw new Error('Expected configured small/medium/large SITL fleet');
const samples=[];const commands=[];const report={started_at:new Date().toISOString(),targets:heights,commands,samples};
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function snapshot(){return Promise.all(vehicles.map(async v=>{
  const d=await(await fetch(`http://127.0.0.1:${v.ui_port}/api/state`)).json();
  if(d.config.device_id!==v.device_id||d.config.sitl_system_id!==v.sysid||d.backend?.backend!=='sitl')throw new Error('Unexpected simulation identity');
  const p=d.state?.payload;
  if(!d.backend.connected||!d.relay?.connected||!p?.freshness?.HEARTBEAT?.fresh||!p?.freshness?.GLOBAL_POSITION_INT?.fresh)throw new Error(`${v.name}: stale flight telemetry`);
  return {name:v.name,device_id:v.device_id,target_m:heights[v.name],armed:p.armed,mode:p.flight_mode,native_mode:d.backend.compatibility.native_custom_mode,...p.position,attitude:p.attitude,prearm:p.state?.statustext,last_command:p.last_command};
}));}
async function command(v,action,params={}){
  const sent_at_ms=Date.now();
  const r=await fetch(`http://127.0.0.1:${v.ui_port}/api/command`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action,params})});
  const d=await r.json();commands.push({name:v.name,action,params,sent_at_ms,response_at_ms:Date.now(),ok:r.ok});
  if(!r.ok)throw new Error(`${v.name} ${action}: ${d.error}`);
}
async function waitAll(predicate,label,timeout){
  const deadline=Date.now()+timeout;
  while(Date.now()<deadline){const states=await snapshot();samples.push({at_ms:Date.now(),phase:label,states});if(predicate(states))return states;await sleep(500);}
  throw new Error(`Timeout: ${label}`);
}
function distance(a,b){const rad=Math.PI/180;const x=(b.lon_deg-a.lon_deg)*rad*6378137*Math.cos((a.lat_deg+b.lat_deg)*rad/2);const y=(b.lat_deg-a.lat_deg)*rad*6378137;return Math.hypot(x,y);}
try{
  const initial=await snapshot();if(initial.some(s=>s.armed||s.relative_alt_m>.5))throw new Error('All test vehicles must start disarmed on the ground');
  report.initial=initial;
  console.log('Arming all three SITLs in parallel');
  await Promise.all(vehicles.map(v=>command(v,'arm')));
  await waitAll(states=>states.every(s=>s.armed),'armed',30000);
  console.log('Issuing simultaneous takeoff: small=5m, medium=10m, large=15m');
  await Promise.all(vehicles.map(v=>command(v,'takeoff',{altitude_m:heights[v.name]})));
  const takeoffs=commands.filter(c=>c.action==='takeoff');report.takeoff_dispatch_spread_ms=Math.max(...takeoffs.map(c=>c.sent_at_ms))-Math.min(...takeoffs.map(c=>c.sent_at_ms));
  let stableSince;
  await waitAll(states=>{
    const stable=states.every(s=>s.armed&&s.native_mode===4&&Math.abs(s.relative_alt_m-s.target_m)<=.35&&Math.abs(s.vz_m_s)<=.25&&Math.hypot(s.vx_m_s,s.vy_m_s)<=.4);
    if(!stable){stableSince=undefined;return false;}stableSince??=Date.now();return Date.now()-stableSince>=4000;
  },'target altitude',120000);
  await Promise.all(vehicles.map(v=>command(v,'hover')));
  const baseline=await waitAll(states=>states.every(s=>s.armed&&s.mode==='LOITER'&&s.native_mode===4),'hover mode',15000);
  console.log('All three reached target altitudes; observing 20 seconds of hover');
  const hover=[];const deadline=Date.now()+20000;
  while(Date.now()<deadline){
    const states=await snapshot();hover.push({at_ms:Date.now(),states});samples.push({at_ms:Date.now(),phase:'hover stability',states});
    for(const s of states){if(!s.armed||s.native_mode!==4||Math.abs(s.relative_alt_m-s.target_m)>.6||Math.abs(s.vz_m_s)>.5||distance(baseline.find(b=>b.name===s.name),s)>1.5)throw new Error(`${s.name}: hover stability exceeded tolerance`);}
    await sleep(500);
  }
  report.final=await snapshot();report.hover_observation_seconds=(hover.at(-1).at_ms-hover[0].at_ms)/1000;
  report.hover_summary=vehicles.map(v=>{
    const states=hover.map(x=>x.states.find(s=>s.name===v.name));const start=baseline.find(s=>s.name===v.name);
    return {name:v.name,target_m:heights[v.name],height_min_m:Math.min(...states.map(s=>s.relative_alt_m)),height_max_m:Math.max(...states.map(s=>s.relative_alt_m)),max_horizontal_drift_m:Math.max(...states.map(s=>distance(start,s))),max_horizontal_speed_m_s:Math.max(...states.map(s=>Math.hypot(s.vx_m_s,s.vy_m_s))),max_vertical_speed_m_s:Math.max(...states.map(s=>Math.abs(s.vz_m_s)))};
  });
  report.passed=true;report.finished_at=new Date().toISOString();
  await writeFile(new URL('./fleet/simultaneous-hover-validation.json',import.meta.url),JSON.stringify(report,null,2));
  console.log(JSON.stringify({passed:true,takeoff_dispatch_spread_ms:report.takeoff_dispatch_spread_ms,hover_observation_seconds:report.hover_observation_seconds,hover_summary:report.hover_summary,final:report.final},null,2));
}catch(error){
  report.passed=false;report.error=error.message;console.error(error.message+'; landing the simulated fleet');
  await Promise.allSettled(vehicles.map(v=>command(v,'land')));
  report.cleanup=await waitAll(states=>states.every(s=>!s.armed&&s.relative_alt_m<.5),'failure cleanup landing',120000).catch(e=>({error:e.message}));
  await writeFile(new URL('./fleet/simultaneous-hover-validation.json',import.meta.url),JSON.stringify(report,null,2));throw error;
}
