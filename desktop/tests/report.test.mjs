import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {configFor,credential,models,threadAction,visibleThreads,selectedThread,healthy}=await server.ssrLoadModule('/frontend/report/state.ts')
test('provider choices never copy keys between origins or prefixes',()=>{
  const empty={profiles:[]}
  const base=configFor('openai',empty)
  assert.equal(base.base,'https://api.openai.com/v1')
  assert.equal(configFor('deepseek',empty).base,'https://api.deepseek.com')
  assert.deepEqual(models.deepseek,['deepseek-chat','deepseek-reasoner'])
  assert.equal(configFor('custom',empty).trusted,false)
  const p={config:base,mask:'••••',credential_id:'ref'}
  const state={profiles:[p]}
  assert.equal(credential(base,state),p)
  assert.equal(credential({...base,base:base.base+'/other'},state),undefined)
  assert.equal(credential({...base,provider:'custom'},state),undefined)
})
test('clear and visibility bind to the selected revision only',()=>{
  const t={id:'1',hidden:false,hash:'abc',health:'ok'}
  const h={...t,id:'2',hidden:true}
  assert.deepEqual(threadAction('visibility',h),{kind:'visibility',hidden:false,id:'2',hash:'abc'})
  assert.deepEqual(threadAction('clear',t),{kind:'clear',id:'1',hash:'abc'})
  assert.deepEqual(visibleThreads([t,h],true),[h])
  assert.equal(selectedThread([t,h],'2'),undefined)
  assert.equal(selectedThread([t,h],'1'),t)
  for(const health of ['truncated','corrupt','unavailable','newer'])assert.ok(!healthy({...t,health}))
})
