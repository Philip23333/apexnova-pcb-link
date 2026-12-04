import net from 'node:net';
import {readFile} from 'node:fs/promises';
import {createSimulator} from './src/app.js';

const config=JSON.parse(await readFile(process.env.SIM_CONFIG_FILE??new URL('./config.json',import.meta.url),'utf8'));
const consolePort=Number(config.console_port??5760);
if(!Number.isInteger(consolePort)||consolePort<1024||consolePort>65535)throw new Error('Invalid SITL console port');
// Each SITL waits for SERIAL0 before opening the telemetry connection.
let consoleSocket;
let retry;
let stopping=false;
function openConsole(){
  if(stopping)return;
  consoleSocket=net.createConnection({host:'127.0.0.1',port:consolePort});
  consoleSocket.on('data',()=>{});
  consoleSocket.on('error',()=>{});
  consoleSocket.on('close',()=>{if(!stopping)retry=setTimeout(openConsole,2000);});
}
openConsole();
const app=await createSimulator({config});
await app.connect({backend:'sitl'});
console.log(JSON.stringify({ui:app.url,sn:app.config.device_id,nativeSysid:config.sitl_system_id??1,port:config.sitl_port}));
for(const signal of ['SIGINT','SIGTERM'])process.once(signal,async()=>{
  stopping=true;clearTimeout(retry);consoleSocket?.destroy();await app.close();process.exit(0);
});
