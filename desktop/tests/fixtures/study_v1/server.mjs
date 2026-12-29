import {fileURLToPath} from 'node:url'
import {fixtures} from './mock.mjs'
import {after} from 'node:test'
import {createServer} from 'vite'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'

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

// Exercise the public projection with live Worker data from ntop_build.py.
if(process.argv[2]==='--verify-notebook'){
  const {preview,caps,request,check,receipt}=JSON.parse(readFileSync(0,'utf8'))
  const p=await load('study/projection.ts')
  assert.equal(p.canBuild(preview),true)
  assert.equal(await p.warningDigest(preview.plan_sha256,preview.warnings_zh),preview.warning_sha256)
  assert.equal(p.validCheckResult(check,request,preview,caps),true)
  assert.equal(p.validBuildReceipt(receipt,receipt.request_id,request.plan_sha256,p.buildEvidence(check,preview)),true)
  const {createElement}=await import('react')
  const {renderToStaticMarkup}=await import('react-dom/server')
  const {GeometryQuality}=await load('study/GeometryQuality.tsx')
  const html=renderToStaticMarkup(createElement(GeometryQuality,{plan:preview}))
  assert.match(html,/法向分离已证明/)
  assert.match(html,/整盒全域连续拓扑/)
  await server.close()
}
