import {matchesNativeWaypoint, translateWaypoint} from './vkfly-waypoint.js';

// Business seq0 is a waypoint; ArduPilot slot0 is Home.
export const finishCommands = [17, 20, 21];

export class MissionBridge {
  constructor(){this.accepted=new Map();this.reset();}
  reset(){this.upload=null;this.read=null;this.count=null;this.clearPending=false;this.verified=[];this.cameraPlan=null;this.terminalSequence=null;}
  status(){return {business_count:this.count,uploading:!!this.upload,reading:!!this.read,verified_items:this.verified.length,home_slot_hidden:true,finish_tail_sequence:this.terminalSequence,yaw_policy:'sitl-auto-null',fixed_yaw_supported:false};}
  fail(data,type=3){return {forward:[],replies:[{name:'MISSION_ACK',payload:{target_system:data.sysid,target_component:data.compid,mission_type:data.payload.mission_type??0,type}}]};}
  down(data,cache){
    const p={...data.payload},name=data.name;
    if((p.mission_type??0)!==0)return this.fail(data);
    if(name==='MISSION_COUNT'){
      if(!Number.isInteger(p.count)||p.count<0||p.count>65533)return this.fail(data,5);
      const h=cache.HOME_POSITION,pos=cache.GLOBAL_POSITION_INT;
      if(!h&&!pos)return this.fail(data,1);
      this.upload={count:p.count,items:new Map(),sender:{sysid:data.sysid,compid:data.compid},home:{
        target_system:p.target_system,target_component:p.target_component,seq:0,frame:0,command:16,current:0,autocontinue:1,
        param1:0,param2:0,param3:0,param4:NaN,x:h?.latitude??pos.lat,y:h?.longitude??pos.lon,
        z:(h?.altitude??(pos.alt-pos.relative_alt))/1000,mission_type:0}};
      this.verified=[];this.cameraPlan=null;this.terminalSequence=null;p.count++;
    }else if(['MISSION_ITEM_INT','MISSION_ITEM'].includes(name)){
      if(!this.upload||!Number.isInteger(p.seq)||p.seq<0||p.seq>=this.upload.count)return this.fail(data,13);
      if(p.command===44010){
        try {
          const translated=translateWaypoint(p);
          this.upload.items.set(p.seq,{original:{...p},...translated});
          Object.assign(p,translated.native);
        } catch {return this.fail(data);}
      } else if(p.command!==16)return this.fail(data);
      else this.upload.items.delete(p.seq);
      if(!Number.isInteger(p.param1??0)||(p.param1??0)<0||(p.param1??0)>65535)return this.fail(data,6);
      // Copter's ordinary-waypoint storage does not retain radius/pass/yaw.
      // Reject requested behaviors we cannot execute instead of pretending support.
      if((p.param2??0)!==0||(p.param3??0)!==0||Number.isFinite(p.param4))return this.fail(data);
      p.seq++;
    }else if(name==='MISSION_REQUEST_LIST'){
      this.cameraPlan=null;
      this.read={count:null,items:new Map(),sender:{sysid:data.sysid,compid:data.compid}};
    }
    else if(['MISSION_REQUEST_INT','MISSION_REQUEST'].includes(name)){
      if(!Number.isInteger(p.seq)||p.seq<0||(this.read?.count!=null&&p.seq>=this.read.count))return this.fail(data,13);
      p.seq++;
    }else if(name==='MISSION_SET_CURRENT'){
      if(!Number.isInteger(p.seq)||p.seq<0)return this.fail(data,13);
      p.seq++;
    }else if(name==='MISSION_CLEAR_ALL'){this.clearPending=true;this.verified=[];this.cameraPlan=null;}
    else if(name==='MISSION_ACK')this.read=null;
    else return this.fail(data);
    return {forward:[{...data,payload:p}],replies:[]};
  }
  up(data){
    const name=data.name,p={...data.payload};
    if((p.mission_type??0)!==0)return {messages:[],internal:[]};
    // Peek at the native last item so reads also hide a previously written
    // finish action after an adapter restart. Business uploads support only 16.
    if(p.target_system===253&&p.target_component===193){
      const pending=this.read?.pendingCount;
      if(!pending)return {messages:[],internal:[]};
      if(['MISSION_ITEM_INT','MISSION_ITEM'].includes(name)&&p.seq===pending.payload.count-1){
        this.terminalSequence=finishCommands.includes(p.command)?p.seq:null;
        const count=Math.max(0,pending.payload.count-1-(this.terminalSequence===null?0:1));
        this.count=count;this.read.count=count;delete this.read.pendingCount;
        if(count===0)this.verified=[];
        return {messages:[{...pending,payload:{...pending.payload,count}}],internal:[]};
      }
      if(name==='MISSION_ACK'&&p.type!==0){
        const sender=this.read.sender;this.read=null;
        return {messages:[{...data,payload:{...p,target_system:sender.sysid,target_component:sender.compid}}],internal:[]};
      }
      return {messages:[],internal:[]};
    }
    if(['MISSION_REQUEST_INT','MISSION_REQUEST'].includes(name)){
      if(!this.upload)return {messages:[],internal:[]};
      if(p.seq===0){
        const home={...this.upload.home};
        // ArduPilot may request with legacy ID40 but accepts/recommends INT items.
        return {messages:[],internal:[{name:'MISSION_ITEM_INT',payload:home,...this.upload.sender}]};
      }
      if(p.seq<1||p.seq>this.upload.count)return {messages:[],internal:[]};
      p.seq--;
    }else if(name==='MISSION_ACK'){
      if(this.upload){if(p.type===0){this.count=this.upload.count;this.accepted=this.upload.items;}this.upload=null;}
      if(this.clearPending){if(p.type===0){this.count=0;this.terminalSequence=null;this.accepted.clear();}this.clearPending=false;}
    }else if(name==='MISSION_COUNT'){
      if(this.read&&p.count>=2){
        this.read.pendingCount={...data,payload:{...p}};
        return {messages:[],internal:[{name:'MISSION_REQUEST_INT',sysid:253,compid:193,payload:{target_system:1,target_component:1,seq:p.count-1,mission_type:0}}]};
      }
      this.terminalSequence=null;
      p.count=Math.max(0,p.count-1);this.count=p.count;
      if(this.read){this.read.count=p.count;if(p.count===0)this.verified=[];}
    }else if(['MISSION_ITEM_INT','MISSION_ITEM'].includes(name)){
      if(p.seq===0||p.seq===this.terminalSequence)return {messages:[],internal:[]};p.seq--;
      if(name==='MISSION_ITEM_INT'&&p.frame===3)p.frame=6;
      else if(name==='MISSION_ITEM_INT'&&p.frame===0)p.frame=5;
      // Temporary simulation contract: Copter owns automatic waypoint yaw.
      // Its stored zero is exposed as unspecified yaw. All other fields still
      // come from this actual readback, even after reconnect or external edits.
      if(p.command===16&&p.param4===0)p.param4=null;
      const item=this.accepted.get(p.seq);
      if(item&&matchesNativeWaypoint(item.native,p)){
        Object.assign(p,Object.fromEntries(['command','param1','param2','param3','param4'].map(field=>[field,item.original[field]])));
      }
      if(this.read){
        this.read.items.set(p.seq,{...p});
        if(this.read.items.size===this.read.count){
          this.verified=[...this.read.items.values()].sort((a,b)=>a.seq-b.seq);
          if(this.verified.every(value=>value.command===44010))this.cameraPlan=this.verified.map(value=>this.accepted.get(value.seq).camera);
        }
      }
    }else if(['MISSION_CURRENT','MISSION_ITEM_REACHED'].includes(name)){
      p.seq=p.seq===0||p.seq===65535||p.seq===this.terminalSequence?65535:p.seq-1;
      if(name==='MISSION_CURRENT'&&this.terminalSequence!==null&&p.total>0)p.total--;
      // Copter 4.7.2 already excludes Home from MISSION_CURRENT.total.
    }
    return {messages:[{...data,name:name==='MISSION_REQUEST'?'MISSION_REQUEST_INT':name,payload:p}],internal:[]};
  }
}
