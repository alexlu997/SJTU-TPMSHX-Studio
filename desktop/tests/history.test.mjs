import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createElement} from 'react'
import {renderToStaticMarkup} from 'react-dom/server'
import {createServer} from 'vite'
import templates from '../fixtures/templates.json' with {type:'json'}

const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,esbuild:{jsx:'automatic'},server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {appendPage,empty,sameEntry,historySource,submissionSource}=await server.ssrLoadModule('/frontend/workbench/historyState.ts')
const row=(n,v=1)=>({number:n,row_version:v,root_job_id:'root'+n,job_id:'job'+n+'-'+v,label:'算例 '+n})
const head={...empty,items:[row(32),row(31)],total:32,next_cursor:'visible:31',index_revision:9,other:2}

test('show verification status and hide stale heat duty and qualification until the seal is ready',async t=>{
  globalThis.window=new EventTarget()
  t.after(()=>{delete globalThis.window})
  const {HistoryRail}=await server.ssrLoadModule('/frontend/workbench/HistoryRail.tsx')
  const render=(check_status,value,state='completed')=>{
    const fields=value===null
      ?{Q:{value:null,unit:null,status:null},converged:null,eligibility:{physical:null,applicability:null,design:null}}
      :{Q:{value,unit:'W/m',status:'available'},converged:true,eligibility:{physical:'passed',applicability:'passed',design:'eligible'}}
    const item={...row(1),state,check_status,...fields}
    return renderToStaticMarkup(createElement(HistoryRail,{state:{list:{...empty,total:1,items:[item]}}}))
  }
  for(const pending of [render('verifying',17370.49),render('verifying',null),render('verifying',null,'lost')]){
    assert.match(pending,/待核验/)
    assert.doesNotMatch(pending,/17370|data-q=|资格通过|已收敛/)
  }
  assert.match(render('ok',5025.49),/data-q="5025.49"/)
})

test('deduplicate attempts by logical root, select a specific job and version',()=>{
  const page=appendPage(head,{items:[row(30),row(31,2)],index_revision:9,next_cursor:'visible:30'},head.next_cursor)
  assert.deepEqual(page.items,[row(32),row(31,2),row(30)])
  assert.equal(page.other,2)
  assert.ok(!sameEntry(head.items[1],page.items[1]))
  assert.ok(!sameEntry(row(32),{...row(32),row_version:2}))
  assert.ok(sameEntry(row(32),head.items[0]))
})
test('discard late pages after insert, filter change or cursor advance',()=>{
  for(const cursor of ['visible:1','hidden:31'])assert.equal(appendPage(head,head,cursor),undefined)
  assert.equal(appendPage(head,{...head,index_revision:10},head.next_cursor),undefined)
  assert.equal(appendPage(head,{...head,index_revision:8},head.next_cursor),undefined)
})
test('history preserves the explicit grid and original mass target independently',()=>{
  const cfg=structuredClone(templates[0].config)
  cfg.fluid_A.mass_flow_kg_s=.02276073333333331
  const original={kind:'history',number:7,label:'算例 7',job_id:row(7).job_id,config_sha256:'5'.repeat(64)}
  const changes=[{field:'df_mode',before:'cfd_smooth',after:'experimental'}]
  const source=historySource(original,cfg,{migration:'复制后改用实验标定外推',changes})
  assert.deepEqual(source.changes,changes)
  assert.equal(source.migration,'复制后改用实验标定外推')
  const prior=structuredClone(cfg)
  cfg.solver.Nx=1
  cfg.fluid_A.mass_flow_kg_s=null
  assert.deepEqual(source.baseline,prior)
  assert.deepEqual(submissionSource(source,cfg),original)
  assert.deepEqual(submissionSource({kind:'file',label:'自定义.json',file_sha256:'2'.repeat(64),baseline:prior},cfg),{kind:'file',label:'自定义.json',file_sha256:'2'.repeat(64)})
})
