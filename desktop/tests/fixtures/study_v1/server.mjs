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
if(process.argv[2]==='--verify-failures'){
  const frames=JSON.parse(readFileSync(0,'utf8'))
  const api=await load('study/api.ts')
  const {BuildFailure}=await load('study/NtopBuild.tsx')
  const {createElement}=await import('react')
  const {renderToStaticMarkup}=await import('react-dom/server')
  const expected=['数据第 0 行（0 起）','数据第 13 行（0 起）','体积闭合相对误差','应有 3 个，实有 2 个']
  assert.equal(frames.length,expected.length)
  for(const [i,frame] of frames.entries()){
    await connect(()=>({ok:true,v:1,data:frame}))
    const checked=await api.study(31,{op:'status',job:frame.job})
    const html=renderToStaticMarkup(createElement(BuildFailure,{error:new api.StudyError(checked.error)}))
    assert.ok(html.includes(expected[i]),html)
    assert.match(html,/未发布文件/)
    if(i<2)assert.match(html,/相位偏差.*0\.02.*0\.01/)
    if(i===2)assert.match(html,/实测 0\.\d+，限值 0\.005/)
  }
  await server.close()
}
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
