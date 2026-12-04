import {distanceM} from './execution-tracker.js';

// Derive compatibility events only from accepted commands and native telemetry.
export class SitlCompatibility {
  constructor(now=Date.now){this.now=now;this.frames=new Map();this.flightSeconds=0;this.distance=0;this.lastPosition=null;this.intent=null;this.mission=null;this.paused=false;}
  fresh(name,maxAge=6000){const f=this.frames.get(name);return f&&this.now()>=f.at&&this.now()-f.at<=maxAge?f.payload:null;}
  begin(original){
    if([400,22,300,44062].includes(original.command)){this.intent=null;this.mission=null;this.paused=false;}
  }
  accepted(original,translated,issuedAt=this.now(),terminalSequence=null){
    if(original.command===193){
      this.intent={kind:original.param1===0?'pause':'resume',original:{...original},issuedAt,stable:null,complete:false};
      if(original.param1===1)this.paused=false;
      return;
    }
    if([300,44062].includes(original.command)){this.mission={issuedAt,sawActive:false,completeSeen:false,stable:null,complete:false,
      finishAction:original.command===44062?original.param3:null,terminalSequence:original.command===44062?terminalSequence:null,terminalObserved:false};this.intent=null;this.paused=false;return;}
    if(![176,20,44063,21,22,192].includes(original.command))return;
    this.intent={kind:original.command===22?'takeoff':original.command===176?'mode':[20,44063].includes(original.command)?'rtl':'other',original:{...original},mode:original.command===176?translated.param2:null,issuedAt,stable:null,complete:false};
    if([20,44063,21].includes(original.command))this.paused=false;
  }
  settled(record,p,condition){
    if(!condition){record.stable=null;return false;}
    if(!record.stable)record.stable={at:this.now(),boot:p.time_boot_ms};
    return this.now()-record.stable.at>=1000&&p.time_boot_ms-record.stable.boot>=1000;
  }
  note(name,p){
    const now=this.now();this.frames.set(name,{payload:{...p},at:now});
    if(name==='MISSION_CURRENT'&&this.mission&&now>=this.mission.issuedAt){
      if(p.mission_state===3)this.mission.sawActive=true;
      if(p.mission_state===5&&this.mission.sawActive)this.mission.completeSeen=true;
      if(this.mission.sawActive&&this.mission.terminalSequence!==null&&p.seq===this.mission.terminalSequence){
        this.mission.terminalObserved=true;this.mission.completeSeen=true;
      }
    }
    if(name!=='GLOBAL_POSITION_INT')return;
    const h=this.fresh('HEARTBEAT'),gps=this.fresh('GPS_RAW_INT'),landed=this.fresh('EXTENDED_SYS_STATE');
    const last=this.lastPosition,dt=last?(p.time_boot_ms-last.payload.time_boot_ms)/1000:0;
    const armed=!!(h?.base_mode&128);
    const airborne=armed&&(landed?![0,1].includes(landed.landed_state):p.relative_alt>500);
    if(last&&now-last.at<=6000&&dt>0&&dt<=2.5&&airborne&&last.airborne){
      this.flightSeconds+=dt;
      const step=distanceM(last.payload.lat/1e7,last.payload.lon/1e7,p.lat/1e7,p.lon/1e7);
      if(gps?.fix_type>=3&&step<=60*dt+5)this.distance+=step;
    }
    this.lastPosition={payload:{...p},at:now,airborne};
    const stopped=Math.hypot(p.vx,p.vy)<=80&&Math.abs(p.vz)<=40,i=this.intent;
    if(i&&now>=i.issuedAt){
      if(i.kind==='takeoff'){
        const target=i.original.param7??i.original.z;
        if(this.settled(i,p,armed&&h&&[4,5].includes(h.custom_mode)&&Number.isFinite(target)&&Math.abs(p.relative_alt/1000-target)<=.6&&stopped))i.complete=true;
      }else if(i.kind==='pause'){
        if(this.settled(i,p,armed&&h?.custom_mode===3&&stopped)){i.complete=true;this.paused=true;}
      }else if(i.kind==='resume'&&armed&&h?.custom_mode===3&&this.fresh('MISSION_CURRENT')?.mission_state===3)i.complete=true;
    }
    const m=this.mission;
    if(m&&now>=m.issuedAt&&this.settled(m,p,m.completeSeen&&armed&&h&&[3,5].includes(h.custom_mode)&&stopped&&!this.paused))m.complete=true;
  }
  vkMode(native){
    const i=this.intent;
    if(native===3&&this.mission?.terminalObserved&&this.mission.finishAction===2&&!this.paused)return 19;
    if(native===3&&this.mission?.terminalObserved&&this.mission.finishAction===1&&!this.paused)return 12;
    if(native===4&&i?.kind==='takeoff'&&i.complete)return 11;
    if(native===3&&(this.paused||this.mission?.complete))return 11;
    if(native===4&&i?.kind==='mode'&&[4,11].includes(i.original.param2))return i.original.param2;
    return ({0:3,1:3,2:3,3:15,4:18,5:11,6:12,9:19,16:4,17:11})[native]??(0x80000000+(native&0x7fffffff));
  }
  fmu(){
    const p=this.fresh('GLOBAL_POSITION_INT'),h=this.fresh('HEARTBEAT');if(!p||!h)return null;
    const nav=this.fresh('NAV_CONTROLLER_OUTPUT'),target=this.fresh('POSITION_TARGET_GLOBAL_INT');
    let distance=nav?.wp_dist;
    if(!Number.isFinite(distance)&&target&&[0,3,5,6].includes(target.coordinate_frame)&&!(target.type_mask&3))distance=distanceM(p.lat/1e7,p.lon/1e7,target.lat_int/1e7,target.lon_int/1e7);
    const mode=this.vkMode(h.custom_mode),i=this.intent;
    let loiter=0;
    if(mode===11){
      if(this.mission?.complete)loiter=3;
      else if(i?.kind==='takeoff'&&i.complete)loiter=9;
      else if(this.paused||i?.kind==='mode')loiter=2;
    }
    return {time_boot_ms:p.time_boot_ms,dist_to_tar:Number.isFinite(distance)?Math.max(0,Math.round(distance*100)):0,
      flight_time:Math.floor(this.flightSeconds),flight_dist:this.distance,ups_volt:0,adc_volt:0,servo_state:0,
      rtl_reason:mode===12?(i?.kind==='rtl'?1:this.mission?.completeSeen?13:0):0,loiter_reason:loiter,s_flag3:0};
  }
  status(){return {native_custom_mode:this.fresh('HEARTBEAT')?.custom_mode,session_relative_metrics:true,paused:this.paused,
    takeoff_complete:this.intent?.kind==='takeoff'&&this.intent.complete,mission_complete:this.mission?.complete??false,
    finish_action:this.mission?.finishAction??null,finish_tail_observed:this.mission?.terminalObserved??false,
    derived:['flight_time','flight_dist','GPS_INPUT','VKINS_STATUS','VKFMU_STATUS','HEARTBEAT.custom_mode'],
    unavailable:['ups_volt','adc_volt','private_servo_state','private_fault_bitmaps','unobserved_RTL_or_loiter_causes'],
    flight_time_s:Math.floor(this.flightSeconds),flight_dist_m:this.distance};}
}
