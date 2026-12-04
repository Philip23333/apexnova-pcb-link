import {finishCommands} from './mission-bridge.js';

// Store the requested finish behavior in ArduPilot's native mission before
// starting it. Private mission exchanges never enter the platform upload flow.
export const FINISH_SENDER={sysid:253,compid:192};
export class MissionFinish {
  constructor({send,start,fail,now=Date.now}){this.send=send;this.start=start;this.fail=fail;this.now=now;this.reset();}
  reset(){this.transaction=null;}
  get active(){return this.transaction!==null;}
  status(){const t=this.transaction;return t?{phase:t.phase,expired:!!t.expired,finish_action:t.data.payload.param3}:null;}
  write(name,payload){this.send(name,{target_system:1,target_component:1,mission_type:0,...payload});}
  begin(data,count){
    if(this.active||!Number.isInteger(count)||count<1){this.fail(data,1,'Mission must be read back before VKFly start');return;}
    this.transaction={data:structuredClone(data),count,at:this.now(),phase:'count'};
    try{this.write('MISSION_REQUEST_LIST',{});}catch(error){this.reject(4,error.message);}
  }
  reject(result,reason){const t=this.transaction;this.transaction=null;if(t)this.fail(t.data,result,reason);}
  cancel(){const t=this.transaction;if(t&&!t.expired){t.expired=true;this.fail(t.data,4,'Mission start cancelled by manual control');}}
  tick(){const t=this.transaction;if(t&&!t.expired&&this.now()-t.at>=6000){t.expired=true;this.fail(t.data,4,'Native finish-action write/readback timed out; reconnect the adapter before retry');}}
  ingest(data){
    const p=data.payload??{};
    if(!data.name.startsWith('MISSION_')||p.target_system!==FINISH_SENDER.sysid||p.target_component!==FINISH_SENDER.compid)return false;
    const t=this.transaction;if(!t||t.expired)return true;
    if(data.name==='MISSION_ACK'&&p.type!==0){this.reject(4,`Native mission rejected finish action: ${p.type}`);return true;}
    if(t.phase==='count'&&data.name==='MISSION_COUNT'){
      if(!Number.isInteger(p.count)||p.count<2){this.reject(4,'Native mission has no business waypoint');return true;}
      t.nativeCount=p.count;t.phase='last';this.write('MISSION_REQUEST_INT',{seq:p.count-1});
    }else if(t.phase==='last'&&data.name==='MISSION_ITEM_INT'&&p.seq===t.nativeCount-1){
      const tail=finishCommands.includes(p.command);
      if(!tail&&p.command!==16){this.reject(3,'Unsupported native mission tail');return true;}
      if(t.nativeCount-(tail?2:1)!==t.count){this.reject(4,'Native mission differs from verified business count');return true;}
      t.slot=t.count+1;
      if(tail){t.phase='waypoint';this.write('MISSION_REQUEST_INT',{seq:t.count});}
      else this.prepareTail(p);
    }else if(t.phase==='waypoint'&&data.name==='MISSION_ITEM_INT'&&p.seq===t.count){
      if(p.command!==16){this.reject(3,'Final business item is not a waypoint');return true;}
      this.prepareTail(p);
    }else if(t.phase==='write'&&['MISSION_REQUEST','MISSION_REQUEST_INT'].includes(data.name)&&p.seq===t.slot){
      this.write('MISSION_ITEM_INT',t.tail);
    }else if(t.phase==='write'&&data.name==='MISSION_ACK'&&p.type===0){
      t.phase='verify';this.write('MISSION_REQUEST_INT',{seq:t.slot});
    }else if(t.phase==='verify'&&data.name==='MISSION_ITEM_INT'&&p.seq===t.slot){
      const frame=f=>f===3?6:f===0?5:f;
      const matches=p.command===t.tail.command&&(p.command===20
        || frame(p.frame)===frame(t.tail.frame)&&p.x===t.tail.x&&p.y===t.tail.y&&Math.abs(p.z-t.tail.z)<0.05);
      if(!matches){this.reject(4,'Native finish action readback mismatch');return true;}
      this.transaction=null;this.start(t.data,t.slot,t.count);
    }
    return true;
  }
  prepareTail(waypoint){
    const t=this.transaction;
    const command=finishCommands[t.data.payload.param3];
    t.tail={seq:t.slot,frame:waypoint.frame,command,current:0,autocontinue:1,
      param1:0,param2:0,param3:0,param4:command===17?NaN:0,x:waypoint.x,y:waypoint.y,z:command===21?0:waypoint.z};
    t.phase='write';this.write('MISSION_WRITE_PARTIAL_LIST',{start_index:t.slot,end_index:t.slot});
  }
}
