import net from 'node:net';
import { EventEmitter } from 'node:events';
import { parser, decode, encode, dialect } from './protocol.js';
import { createVkflyDialect } from '../vendor/mavlink-json-bridge/dialect.js';
import { SitlCompatibility } from './sitl-compatibility.js';
import { MissionBridge } from './mission-bridge.js';
import { componentVersionMessages } from './component-version.js';
import { MissionFinish, FINISH_SENDER } from './mission-finish.js';

// ArduPilot extension, verified against mavlink/c_library_v2
// ardupilotmega/mavlink_msg_camera_feedback.h (ID 180, CRC 52, length 45/47).
// Keep this on the SITL socket; the relay continues to use the VKFly dialect.
export function createSitlDialect(){
  const result=createVkflyDialect();
  const layout=[['time_usec','uint64_t',8,0],['lat','int32_t',4,4],['lng','int32_t',4,5],
    ['alt_msl','float',4,6],['alt_rel','float',4,7],['roll','float',4,8],['pitch','float',4,9],
    ['yaw','float',4,10],['foc_len','float',4,11],['img_idx','uint16_t',2,3],
    ['target_system','uint8_t',1,1],['cam_idx','uint8_t',1,2],['flags','uint8_t',1,12],['completed_captures','uint16_t',2,13]];
  const message={id:180,name:'CAMERA_FEEDBACK',crcExtra:52,fields:layout.map(([name,type,size,origOrder])=>({name,type,crcType:type,size,origOrder,arrayLength:0,enumName:null,extension:name==='completed_captures'}))};
  result.messages.set(180,message);result.messages.set(message.name,message);return result;
}

const apToVk={0:3,3:15,4:18,5:11,6:12,9:19};
const vkToAp={3:0,4:4,11:4,12:6,18:4,19:9};
const common=new Set(['HEARTBEAT','GLOBAL_POSITION_INT','ATTITUDE','SYS_STATUS','VFR_HUD','LOCAL_POSITION_NED','SCALED_IMU','SCALED_IMU2','VIBRATION','MISSION_CURRENT','MISSION_ITEM_REACHED','MISSION_COUNT','MISSION_ACK','MISSION_ITEM_INT','MISSION_ITEM','MISSION_REQUEST_INT','MISSION_REQUEST','HOME_POSITION','EXTENDED_SYS_STATE','NAV_CONTROLLER_OUTPUT','SYSTEM_TIME','STATUSTEXT','POSITION_TARGET_GLOBAL_INT','PARAM_VALUE']);

export class SitlBackend extends EventEmitter {
  constructor(config){super();this.config=config;this.nativeSysid=Number(config.sitl_system_id??1);if(!Number.isInteger(this.nativeSysid)||this.nativeSysid<1||this.nativeSysid>250)throw new Error("Invalid SITL system ID");this.now=config.now??Date.now;this.dialect=createSitlDialect();this.socket=null;this.connected=false;this.seq=0;this.cache={};this.pending=new Map();this.photos=[];this.compatibility=new SitlCompatibility(this.now);this.missions=new MissionBridge();this.preparation=null;this.photoKeys=new Set();this.stopped=true;}
  status(){return {backend:'sitl',connected:this.connected,native_system_id:this.nativeSysid,sitl_port:Number(this.config.sitl_port),photos:this.photos,mission:this.missions.status(),preparing_guided:!!this.preparation,preparing_mission_finish:this.finish?.status()??null,compatibility:this.compatibility.status(),unresolved_commands:[...this.pending.keys()]};}
  start(){
    if(this.socket&&!this.socket.destroyed)return;
    if(this.config.sitl_host!=='127.0.0.1'||!Number.isInteger(Number(this.config.sitl_port))||Number(this.config.sitl_port)<1024||Number(this.config.sitl_port)>65535)throw new Error('SITL backend requires a valid loopback simulation port');
    this.stopped=false;
    this.finish=new MissionFinish({now:this.now,
      send:(name,payload)=>this.write(name,payload,FINISH_SENDER.sysid,FINISH_SENDER.compid),
      fail:(data,result,reason)=>{this.reject(data,result);this.emit('warning',reason);},
      start:(data,slot,count)=>{
        this.missions.terminalSequence=slot;this.missions.count=count;
        this.compatibility.begin(data.payload);
        this.dispatch(data,data.payload,{...data.payload,command:300,param1:0,param2:0,param3:0});
      }});
    this.stream=parser(this.dialect);this.socket=net.createConnection({host:this.config.sitl_host,port:Number(this.config.sitl_port)});this.socket.setNoDelay(true);
    this.socket.on('data',bytes=>{for(const frame of this.stream.push(bytes)){
      if(frame.checksumOk!==true||frame.sysid!==this.nativeSysid||frame.compid!==1)continue;
      try{this.ingest({...decode(frame,this.dialect),sysid:1});}catch(error){this.emit('warning',error.message);}
    }});
    this.socket.on('error',error=>this.emit('warning',`SITL: ${error.message}`));
    this.socket.on('close',()=>{this.connected=false;clearInterval(this.timer);this.cache={};this.pending.clear();this.preparation=null;this.missions.reset();this.compatibility=new SitlCompatibility(this.now);if(!this.stopped){this.emit('warning','SITL disconnected; retrying local simulation in 2s');this.retry=setTimeout(()=>this.start(),2000);}});
    this.timer=setInterval(()=>{
      if(!this.connected)return;
      this.finish?.tick();
      if(this.now()-(this.heartbeatAt??0)>10000){this.socket.destroy();return;}
      if(this.preparation&&this.now()-this.preparation.at>8000){const prep=this.preparation;this.preparation=null;this.reject(prep.data,4);this.emit('warning','GUIDED preparation timed out');}
      this.write('HEARTBEAT',{type:6,autopilot:8,base_mode:0,custom_mode:0,system_status:0,mavlink_version:3},253,191);
      const fmu=this.compatibility.fmu();if(fmu)this.emitMessage('VKFMU_STATUS',fmu);
      for(const [id,pending] of this.pending)if(!pending.expired&&this.now()-pending.at>8000){pending.expired=true;this.emit('warning',`SITL command ${id} ACK timeout; quarantined until late reply or reconnection`);}
    },1000);
    this.timer.unref();
  }
  stop(){this.stopped=true;clearTimeout(this.retry);clearInterval(this.timer);this.socket?.destroy();this.socket=null;this.connected=false;this.pending.clear();this.preparation=null;this.finish?.reset();}
  write(name,payload,sysid=255,compid=190){
    if(!this.socket||this.socket.destroyed||!this.socket.writable)throw new Error('SITL is not connected');
    if(this.socket.writableLength>1024*1024)throw new Error('SITL write backlog');
    // Each relay connection addresses its own virtual system 1. Translate only at
    // this private SITL socket boundary; GCS reply targets must stay unchanged.
    payload={...payload};
    if(payload.target_system===1)payload.target_system=this.nativeSysid;
    const bytes=encode(name,payload,this.seq++,sysid,compid);
    this.socket.write(bytes);
    if(name!=='HEARTBEAT')this.emit('wire',{name,payload,sysid,compid,wire_sysid:bytes[5],wire_compid:bytes[6],bytes:bytes.length});
  }
  emitMessage(name,payload){this.emit('message',{name,sysid:1,compid:1,payload});}
  holdPosition(){
    const p=this.compatibility.fresh('GLOBAL_POSITION_INT');if(!p)throw new Error('No fresh position for GUIDED hold');
    this.write('SET_POSITION_TARGET_GLOBAL_INT',{time_boot_ms:p.time_boot_ms,target_system:1,target_component:1,coordinate_frame:6,type_mask:3576,
      lat_int:p.lat,lon_int:p.lon,alt:p.relative_alt/1000,vx:0,vy:0,vz:0,afx:0,afy:0,afz:0,yaw:0,yaw_rate:0});
  }
  reject(data,result=3){this.emitMessage('COMMAND_ACK',{command:data.payload.command,result,result_param2:0,progress:0,target_system:data.sysid,target_component:data.compid});}
  tryPrepared(){
    const prep=this.preparation;
    if(prep?.accepted&&this.compatibility.fresh('HEARTBEAT')?.custom_mode===4){this.preparation=null;prep.dispatch();}
  }
  dispatch(data,original,p){
    this.pending.set(p.command,{original:original.command,originalPayload:{...original},translated:p,sysid:data.sysid,compid:data.compid,at:this.now()});
    try{this.write(data.name,p,data.sysid,data.compid);}catch(error){this.pending.delete(p.command);this.reject(data,4);this.emit('warning',error.message);}
  }
  command(data){
    const original={...data.payload};const p={...original};
    if(p.target_system&&p.target_system!==1 || p.target_component&&p.target_component!==1)return;
    if(!this.connected){if(data.name.startsWith('COMMAND_'))this.reject(data,1);else if(data.name.startsWith('MISSION_'))this.emitMessage('MISSION_ACK',{target_system:data.sysid,target_component:data.compid,type:1,mission_type:p.mission_type??0});return;}
    if(data.name==='HEARTBEAT')return;
    if(data.name==='SET_MODE'){
      if(vkToAp[p.custom_mode]===undefined){this.emit('warning',`Unmapped VK mode ${p.custom_mode}`);return;}
      const hold=[4,11].includes(p.custom_mode);if(hold&&!this.compatibility.fresh('GLOBAL_POSITION_INT'))return;
      p.custom_mode=vkToAp[p.custom_mode];this.write(data.name,p,data.sysid,data.compid);if(hold)this.holdPosition();return;
    }
    if(data.name.startsWith('MISSION_')){
      if(this.finish?.active){this.emitMessage('MISSION_ACK',{target_system:data.sysid,target_component:data.compid,type:1,mission_type:p.mission_type??0});return;}
      const result=this.missions.down(data,this.cache);
      for(const reply of result.replies)this.emitMessage(reply.name,reply.payload);
      for(const message of result.forward)this.write(message.name,message.payload,message.sysid,message.compid);
      return;
    }
    if(data.name!=='COMMAND_LONG'&&data.name!=='COMMAND_INT'){
      if(data.name.startsWith('MISSION_')||['PARAM_REQUEST_LIST','PARAM_REQUEST_READ','PARAM_SET','REQUEST_DATA_STREAM'].includes(data.name))this.write(data.name,p,data.sysid,data.compid);
      return;
    }
    const manual=[20,21,44063].includes(p.command)||p.command===400&&p.param1===0;
    if(manual&&this.finish?.active)this.finish.cancel();
    if(p.command===176){if(vkToAp[p.param2]===undefined){this.reject(data);return;}p.param2=vkToAp[p.param2];}
    if(p.command===176&&[4,11].includes(original.param2)&&!this.compatibility.fresh('GLOBAL_POSITION_INT')){this.reject(data,1);return;}
    if(p.command===22&&data.name==='COMMAND_LONG'&&(!Number.isFinite(p.param7)||p.param7<=0)){this.reject(data,2);return;}
    if(p.command===400&&p.param2!==0){this.reject(data);return;}
    if(p.command===44062){
      if(data.name!=='COMMAND_LONG'||!(p.param1===0||Number.isNaN(p.param1))||p.param2!==0||![0,1,2].includes(p.param3)){
        this.reject(data,3);return;
      }
      if(this.pending.size||this.preparation||this.finish?.active||!this.finish||this.missions.upload||this.missions.read||this.missions.clearPending){this.reject(data,1);return;}
      if(!(this.compatibility.fresh('HEARTBEAT')?.base_mode&128)){this.reject(data,2);return;}
      this.finish.begin(data,this.missions.count);return;
    }
    if(p.command===44063){if(p.param2!==0){this.reject(data);return;}p.command=20;}
    else if(p.command>=44000){this.reject(data);return;}
    if(!dialect.enums.get('MAV_CMD')?.byValue.has(p.command)){this.reject(data);return;}
    if(this.pending.has(p.command)||this.preparation||this.finish?.active&&!manual){this.reject(data,1);return;}
    const versions=componentVersionMessages(data,this.config);
    if(versions){for(const message of versions)this.emitMessage(message.name,message.payload);return;}
    if(p.command===193&&![0,1].includes(p.param1)){this.reject(data,2);return;}
    // Copter 4.7.2 accepts only zero start/end; zero means its first real slot1.
    if(p.command===300&&((p.param1??0)!==0||(p.param2??0)!==0)){this.reject(data,3);return;}
    this.compatibility.begin(original);
    const h=this.compatibility.fresh('HEARTBEAT');
    if((p.command===400&&p.param1===1||p.command===22)&&h?.custom_mode!==4){
      if(!h){this.reject(data,1);return;}
      this.preparation={data,at:this.now(),accepted:false,dispatch:()=>this.dispatch(data,original,p)};
      this.write('COMMAND_LONG',{target_system:1,target_component:1,command:176,confirmation:0,param1:1,param2:4,param3:0,param4:0,param5:0,param6:0,param7:0},253,191);
      return;
    }
    this.dispatch(data,original,p);
  }
  ingest(data){
    const p={...data.payload};
    if(!this.connected&&data.name!=='HEARTBEAT')return;
    if(data.name.startsWith('MISSION_')||data.name==='COMMAND_ACK')this.emit('native',{...data,payload:p});
    if(this.finish?.ingest(data))return;
    this.cache[data.name]={...p};this.compatibility.note(data.name,p);
    if(data.name==='HEARTBEAT'){
      this.heartbeatAt=this.now();
      if(p.autopilot!==3){this.emit('warning','Local port is not ArduCopter SITL');this.stop();return;}
      if(!this.connected){
        this.connected=true;this.write('REQUEST_DATA_STREAM',{target_system:1,target_component:1,req_stream_id:0,req_message_rate:5,start_stop:1},253,191);
        for(const id of [0,242,245,62,42])this.write('COMMAND_LONG',{target_system:1,target_component:1,command:511,param1:id,param2:500000,param3:0,param4:0,param5:0,param6:0,param7:0,confirmation:0},253,191);
        this.emit('ready');
      }
      this.tryPrepared();
      // Reserve the high bit for native modes without a VKFly equivalent;
      // never disguise an unknown flight mode as STANDBY.
      p.custom_mode=this.compatibility.vkMode(p.custom_mode);p.autopilot=30;
      // ArduPilot can remain STANDBY while armed on the ground. VKFly uses
      // ACTIVE/STANDBY as its motor state; keep boot and fault states intact.
      if([3,4].includes(p.system_status))p.system_status=(p.base_mode&128)?4:3;
    }
    if(data.name==='GLOBAL_POSITION_INT')this.positionAt=this.now();
    if(data.name==='SYS_STATUS'){
      if(p.voltage_battery!==65535)p.voltage_battery=Math.round(p.voltage_battery/10);
      for(const name of ['errors_count1','errors_count2','errors_count3','errors_count4'])p[name]=0;
    }
    if(data.name==='COMMAND_ACK'){
      if(p.command===176&&p.target_system===253&&p.target_component===191&&this.preparation){
        if(p.result===5)return;
        if(p.result===0){this.preparation.accepted=true;this.tryPrepared();}
        else{const prep=this.preparation;this.preparation=null;this.reject(prep.data,p.result);}
        return;
      }
      const pending=this.pending.get(p.command);
      if(!pending)return;
      if(p.target_system && p.target_system!==pending.sysid || p.target_component && p.target_component!==pending.compid)return;
      if(p.result!==5)this.pending.delete(p.command);
      if(pending.expired){this.emit('warning',`Discarded late SITL ACK ${p.command}`);return;}
      if(p.result===0){
        this.compatibility.accepted(pending.originalPayload,pending.translated,pending.at,this.missions.terminalSequence);
        if(pending.original===176&&[4,11].includes(pending.originalPayload.param2))this.holdPosition();
      }
      p.command=pending.original;p.target_system=pending.sysid;p.target_component=pending.compid;this.emitMessage('COMMAND_ACK',p);return;
    }
    if(data.name==='GPS_RAW_INT'){
      const position=this.cache.GLOBAL_POSITION_INT??{};
      this.emitMessage('GPS_INPUT',{time_usec:p.time_usec,lat:p.lat,lon:p.lon,alt:p.alt/1000,hdop:p.eph/100,vdop:p.epv/100,
        vn:(position.vx??0)/100,ve:(position.vy??0)/100,vd:(position.vz??0)/100,fix_type:p.fix_type,satellites_visible:p.satellites_visible,
        gps_id:0,time_week:0,time_week_ms:0,ignore_flags:224,speed_accuracy:0,horiz_accuracy:0,vert_accuracy:0});
      this.emitMessage('VKINS_STATUS',{time_boot_ms:position.time_boot_ms??0,nav_status:p.fix_type>=3?1:0,g0:0,raw_latitude:p.lat,raw_longitude:p.lon,
        raw_gps_alt:p.alt/1000,baro_alt:(position.relative_alt??0)/1000,temperature:0,solv_psat_num:p.satellites_visible,solv_hsat_num:0,mag_calib_stage:0,vibe_coe:0,s_flag1:0,s_flag2:0,s_flag3:0,s_flag4:0,s_flag5:0,s_flag6:0});
      return;
    }
    if(data.name==='CAMERA_FEEDBACK'){
      // These enum values are not bit masks: ArduPilot emits PHOTO=0.
      // VIDEO=1 and OPENLOOP=4 do not prove a still capture.
      if(![0,3].includes(p.flags)){this.emit('warning',`Camera feedback flags=${p.flags} is not a confirmed still capture`);return;}
      const key=`${p.cam_idx}:${p.img_idx}:${p.time_usec}`;if(this.photoKeys.has(key))return;this.photoKeys.add(key);if(this.photoKeys.size>400)this.photoKeys.delete(this.photoKeys.values().next().value);
      const image={index:p.img_idx,timestamp:this.now(),latitude:p.lat/1e7,longitude:p.lng/1e7,altitude_m:p.alt_rel,simulated:true};
      this.photos.push(image);if(this.photos.length>200)this.photos.shift();this.emit('photo',image);
      this.emitMessage('CAMERA_IMAGE_CAPTURED',{time_boot_ms:this.cache.GLOBAL_POSITION_INT?.time_boot_ms??0,time_utc:0,camera_id:0,
        lat:p.lat,lon:p.lng,alt:Math.round(p.alt_msl*1000),relative_alt:Math.round(p.alt_rel*1000),q:[0,0,0,0],image_index:p.img_idx,capture_result:1,file_url:''});return;
    }
    if(data.name==='CAMERA_IMAGE_CAPTURED'){
      if(p.capture_result===1){const key=`standard:${p.camera_id}:${p.image_index}:${p.time_boot_ms}`;if(this.photoKeys.has(key))return;this.photoKeys.add(key);if(this.photoKeys.size>400)this.photoKeys.delete(this.photoKeys.values().next().value);const image={index:p.image_index,timestamp:this.now(),latitude:p.lat/1e7,longitude:p.lon/1e7,altitude_m:p.relative_alt/1000,simulated:true};this.photos.push(image);if(this.photos.length>200)this.photos.shift();this.emit('photo',image);}
      this.emitMessage(data.name,p);return;
    }
    if(data.name.startsWith('MISSION_')){
      const result=this.missions.up({...data,payload:p});
      for(const message of result.internal)this.write(message.name,message.payload,message.sysid,message.compid);
      for(const message of result.messages){
        if(message.name==='MISSION_ITEM_REACHED' && this.missions.cameraPlan){
          const seq=message.payload.seq;
          if(seq<this.missions.count)this.emit('waypoint', {seq, position:this.cache.GLOBAL_POSITION_INT});
        }else this.emitMessage(message.name,message.payload);
      }
      return;
    }
    if(common.has(data.name))this.emitMessage(data.name,p);
  }
}
