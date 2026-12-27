import {fileURLToPath} from 'node:url'
import {fixtures} from './mock.mjs'
import {after} from 'node:test'
import {createServer} from 'vite'

const root=fileURLToPath(new URL('../../../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false,ws:false},
  esbuild:{jsx:'automatic'},optimizeDeps:{noDiscovery:true}})
globalThis.window=new EventTarget()
window.__TM1_WORKSPACE__='study-test'
globalThis.document={documentElement:{dataset:{}}}
after(()=>{delete globalThis.window;delete globalThis.document;return server.close()})
export const load=path=>server.ssrLoadModule('/frontend/'+path)
export async function connect(handler,generation=31){
  window.__TAURI_INTERNALS__={invoke:async(method,args)=>method==='connect'?
    {hello:fixtures().hello,workspace_id:window.__TM1_WORKSPACE__,generation,workspace_mode:'test'}:handler(method,args)}
  await (await load('bridge.ts')).open()
}
