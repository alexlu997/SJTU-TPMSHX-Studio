import {readFileSync} from 'node:fs'
import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,esbuild:{jsx:'automatic'},server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {applyOptimisticService,customService,credential,addModels,examples,thumbnail,menuPosition,threadAction,visibleThreads,selectedThread,healthy}=await server.ssrLoadModule('/frontend/report/state.ts')
test('provider choices never copy keys between origins or prefixes',()=>{
  const base={...customService('service-1'),base_url:'https://example.org/v1'}
  assert.equal(base.trusted,false)
  const p={service:base,mask:'••••',credential_id:'ref'}
  const state={services:[p]}
  const m={id:'research/alpha',display_name:'研究模型',reasoning:true}
  const added=addModels(base,[m])
  assert.equal(added.model,m.id)
  assert.deepEqual(addModels(added,[{...m,reasoning:false}]).models,[m])
  assert.equal(credential(base,state),p)
  assert.equal(credential({...base,base_url:base.base_url+'/other'},state),undefined)
  assert.equal(credential({...base,provider_id:'custom'},state),undefined)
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

test('home uses the four templates in a stable order and projects their real port windows',()=>{
  const ids=['shanghai-2d','shanghai-3d','air-2d','air-3d']
  const templates=ids.map(id=>({id})).reverse()
  assert.deepEqual(examples(templates).map(t=>t.id),ids)
  assert.equal(examples(templates)[0],templates[3])
  const read=path=>JSON.parse(readFileSync(new URL(path,import.meta.url),'utf8'))
  const shanghai=read('../fixtures/shanghai.json')
  for(const Nz of [1,10]){
    const v=thumbnail({...shanghai,solver:{Nz}})
    assert.equal(v.dimensions,Nz===1?'182×42 mm':'182×42×42 mm')
    for(const [actual,mm] of [[v.inlet,[133,175]],[v.outlet,[7,49]]]){
      assert.deepEqual(actual.map(x=>Math.round(x*182)),mm)
    }
  }
  for(const name of ['air_2d','air_3d']){
    const t=thumbnail(read('../../examples/cases/'+name+'.json'))
    assert.equal(t.dimensions,name==='air_2d'?'182×42 mm':'60×30×30 mm')
    assert.deepEqual(t.inlet,[0,1])
    assert.deepEqual(t.outlet,[0,1])
  }
})
test('thread menus fit the screen after the confirmation row changes their height',()=>{
  const viewport={width:940,height:610}
  for(const height of [78,118,164])for(const right of [110,901,940])for(const top of [18,350,570]){
    const p=menuPosition({right,top,bottom:top+28},{height,width:196},viewport)
    assert.ok(p.left>=8&&p.left+196<=932)
    assert.ok(p.top>=8&&p.top+height<=602)
    assert.ok(p.top>=top+28||p.top+height<=top)
  }
})

test('optimistic model and effort updates never mutate confirmed settings and evidenceIndex provides O(1) maps',async()=>{
  const {evidenceIndex}=await server.ssrLoadModule('/frontend/report/protocol.ts')
  const confirmed={
    version:1,active:'openai',
    services:[
      {service:{...customService('openai'),model:'gpt-6',models:[{id:'gpt-6',display_name:'GPT-6',reasoning:true,reasoning_effort:'medium'}]},mask:'••1',credential_id:'c1',health:'ok'},
      {service:{...customService('deepseek'),model:'deepseek-chat',models:[{id:'deepseek-chat',display_name:'Chat',reasoning:false},{id:'deepseek-reasoner',display_name:'Reasoner',reasoning:true,reasoning_effort:'high'}]},mask:'••2',credential_id:'c2',health:'ok'}
    ]
  }
  const updatedService={...confirmed.services[1].service,model:'deepseek-reasoner'}
  const optimistic=applyOptimisticService(confirmed,updatedService)
  assert.equal(optimistic.active,'deepseek')
  assert.equal(optimistic.services[1].service.model,'deepseek-reasoner')
  assert.equal(confirmed.active,'openai')
  assert.equal(confirmed.services[1].service.model,'deepseek-chat')

  const set1={id:'s1',seq:3,format:'FactSet/v1',origin:'binding',thread_id:'t1',runs:[{job_id:'j1'}],comparison:null}
  const set2={id:'s2',seq:5,format:'FactSet/v1',origin:'compare',thread_id:'t1',runs:[{job_id:'j2'}],comparison:null}
  const idx=evidenceIndex([
    {seq:1,kind:'sweep',data:{sweep_id:'sw1',sweep_hash:'h'},approved:{sweep_id:'sw1',sweep_hash:'h',selected_indices:[0],failure_policy:'stop_on_error',point_requests:['r1']}},
    {seq:2,kind:'binding',binding:{job_id:'j1',request_id:'r1',number:1}},
    {seq:3,kind:'evidence',set:set1},
    {seq:5,kind:'evidence',set:set2}
  ])
  assert.equal(idx.bySeq.get(3),set1)
  assert.equal(idx.bySeq.get(5),set2)
  assert.equal(idx.bindingByJob.get('j1'),set1)
  assert.deepEqual(idx.setsBySweep.get('sw1'),[set1])
})

test('useReport protects drafts, model choices and one-shot approvals across requests',async t=>{
  const React=await import('react')
  const {createRoot}=await import('react-dom/client')
  const {effortCommit}=await server.ssrLoadModule('/frontend/report/effort.ts')

  const prevKeys=['IS_REACT_ACT_ENVIRONMENT','window','document','HTMLElement','Element','Node','HTMLIFrameElement']
  const savedGlobals=Object.fromEntries(prevKeys.map(k=>[k,Object.getOwnPropertyDescriptor(globalThis,k)]))
  globalThis.IS_REACT_ACT_ENVIRONMENT=true
  class FakeNode{
    constructor(tag){this.tagName=tag;this.nodeType=1;this.childNodes=[];this.style={setProperty(){}};this.dataset={};this.attrs=new Map();this.ownerDocument=null;this.parentNode=null}
    get parentElement(){return this.parentNode}
    appendChild(c){c.parentNode=this;this.childNodes.push(c);return c}
    removeChild(c){const i=this.childNodes.indexOf(c);if(i>=0)this.childNodes.splice(i,1);c.parentNode=null;return c}
    insertBefore(c,ref){c.parentNode=this;const i=this.childNodes.indexOf(ref);if(i<0)this.childNodes.push(c);else this.childNodes.splice(i,0,c);return c}
    setAttribute(k,v){this.attrs.set(k,String(v))}
    removeAttribute(k){this.attrs.delete(k)}
    addEventListener(){}
    removeEventListener(){}
  }
  const win=new EventTarget()
  win.__TM1_WORKSPACE__='report-test'
  const doc={nodeType:9,defaultView:win,documentElement:null,activeElement:null,
    createElement:t=>Object.assign(new FakeNode(t.toUpperCase()),{ownerDocument:doc}),
    createTextNode:s=>({nodeType:3,nodeValue:s,ownerDocument:doc}),addEventListener(){},removeEventListener(){}}
  doc.documentElement=doc.createElement('html')
  win.document=doc;win.HTMLElement=FakeNode;win.Element=FakeNode;win.Node=FakeNode;win.HTMLIFrameElement=class extends FakeNode{}
  Object.assign(globalThis,{window:win,document:doc,HTMLElement:FakeNode,Element:FakeNode,Node:FakeNode,HTMLIFrameElement:win.HTMLIFrameElement})

  const deferred=()=>{let resolve,reject;const promise=new Promise((res,rej)=>{resolve=res;reject=rej});return {promise,resolve,reject}}
  const mkService=(id,model,effort)=>({
    ...customService(id),display_name:id,model,
    models:[{id:model,display_name:model,reasoning:true,reasoning_effort:effort}]
  })
  let persisted={
    version:1,active:'openai',
    services:[
      {service:mkService('openai','gpt-6','medium'),mask:'••1',credential_id:'c1',health:'ok'},
      {service:mkService('deepseek','deepseek-reasoner','high'),mask:'••2',credential_id:'c2',health:'ok'}
    ]
  }
  const threadA={id:'t-a',title:'A',hidden:false,utc_ms:1,seq:1,hash:'hash-a',status:'active',health:'ok'}
  const threadB={id:'t-b',title:'B',hidden:false,utc_ms:2,seq:1,hash:'hash-b',status:'active',health:'ok'}
  let saveHandler=async service=>{
    persisted={...persisted,active:service.provider_id,services:persisted.services.map(p=>p.service.provider_id===service.provider_id?{...p,service}:p)}
    return persisted
  }
  const sends=[]
  let cbId=1
  win.__TAURI_EVENT_PLUGIN_INTERNALS__={unregisterListener(){}}
  win.__TAURI_INTERNALS__={
    transformCallback:()=>cbId++,
    unregisterCallback(){},
    invoke:async(method,args)=>{
      if(method==='connect')return {hello:{desktop_physics:'hx-v1',phase_v2:true,resources_sha256:'c'.repeat(64)},workspace_id:'report-test',generation:7,workspace_mode:'test'}
      if(method==='plugin:event|listen')return cbId++
      if(method==='plugin:event|unlisten')return null
      if(method==='report_settings'){
        if(args.action.kind==='read')return persisted
        if(args.action.kind==='save')return saveHandler(args.action.service)
      }
      if(method==='report_memory_read')return {enabled:false,content:'',health:'ok',warning:''}
      if(method==='report_sweep_status')return null
      if(method==='report_context_stats')return {estimated_tokens:100,threshold:10000,sealed_runs:0,can_compact:false,can_compact_local:false,memory_enabled:false,memory_bytes:0}
      if(method==='report_reconcile')return {hash:args.hash,next_seq:null,attempts:[]}
      if(method==='report_threads'){
        if(args.action.kind==='list')return {items:[threadA,threadB],rebuilt:false}
        if(args.action.kind==='open'){
          const row=args.action.id==='t-b'?threadB:threadA
          return {...row,events:[]}
        }
        if(args.action.kind==='create')return {...threadA,events:[]}
      }
      if(method==='report_send'){
        sends.push({
          id:args.message.id,text:args.message.text,provider_id:args.message.provider_id,
          persistedActive:persisted.active,
          persistedEffort:persisted.services.find(p=>p.service.provider_id===args.message.provider_id)?.service.models[0].reasoning_effort
        })
        return {hash:args.message.hash}
      }
      return null
    }
  }

  const bridge=await server.ssrLoadModule('/frontend/bridge.ts')
  await bridge.open()
  const {useReport}=await server.ssrLoadModule('/frontend/report/useReport.ts')

  let flowRef
  const accepted=[]
  const slider=effortCommit()
  function Harness({gen}){
    flowRef=useReport(gen,job=>accepted.push(job))
    React.useLayoutEffect(()=>{
      flowRef.registerEffortFlush({flush:()=>slider.flush(),pending:()=>slider.pending()})
      return ()=>flowRef.registerEffortFlush(undefined)
    },[flowRef.registerEffortFlush])
    return null
  }
  const container=doc.createElement('div')
  const root=createRoot(container)

  try{
    await React.act(async()=>{root.render(React.createElement(Harness,{gen:7}))})
    await React.act(async()=>{await flowRef.act('open',threadA)})
    assert.equal(flowRef.doc.id,'t-a')

    // P7-FE-01 Case 1: keyboard effort change flushed on pointerdown fails BEFORE click -> send aborts, preserves error & draft.
    let rolledBack=0
    saveHandler=async()=>{throw Error('保存思考强度失败')}
    const highSvc=mkService('openai','gpt-6','high')
    await React.act(async()=>{
      flowRef.compose({text:'hello'})
      slider.submit(()=>flowRef.choose(highSvc),()=>{rolledBack++},false)
      await slider.flush()
    })
    assert.equal(rolledBack,1)
    assert.match(flowRef.error,/保存思考强度失败/)
    await React.act(async()=>{await flowRef.send('hello',[],false)})
    assert.equal(sends.length,0,'click after failed pointerdown flush must not send with stale Medium')
    assert.match(flowRef.error,/保存思考强度失败/)
    assert.equal(flowRef.draft.text,'hello')
    assert.equal(flowRef.busy,false)

    // P7-FE-01 Case 2: failure happens AFTER click -> 0 sends, unlocks busy, preserves error & draft.
    let gate=deferred()
    saveHandler=()=>gate.promise
    await React.act(async()=>{
      slider.submit(()=>flowRef.choose(highSvc),()=>{rolledBack++},false)
    })
    let sendP
    await React.act(async()=>{sendP=flowRef.send('hello',[],false)})
    assert.equal(flowRef.busy,true)
    await React.act(async()=>{gate.reject(Error('写盘失败'));await sendP})
    assert.equal(sends.length,0)
    assert.equal(flowRef.busy,false)
    assert.match(flowRef.error,/写盘失败/)
    assert.equal(flowRef.draft.text,'hello')

    // P7-FE-01 Case 3: cross-provider switch fails before click -> 0 sends, stays on openai, preserves error.
    saveHandler=async()=>{throw Error('切换服务失败')}
    await React.act(async()=>{await flowRef.choose(mkService('deepseek','deepseek-reasoner','high'))})
    assert.equal(flowRef.data.active,'openai')
    await React.act(async()=>{await flowRef.send('hello',[],false)})
    assert.equal(sends.length,0,'cross-provider failure must not send with old provider')
    assert.match(flowRef.error,/切换服务失败/)

    // P7-FE-01 Case 3b: deleting an unrelated provider, refreshing report, or switching thread must NOT unlock a failed choice or hide choiceError.
    await React.act(async()=>{flowRef.update({...persisted,services:persisted.services.filter(p=>p.service.provider_id!=='custom-c')},false)})
    await React.act(async()=>{await flowRef.send('hello',[],false)})
    assert.equal(sends.length,0,'unrelated settings update must not clear failed choice lock')
    assert.match(flowRef.error,/切换服务失败/)
    await React.act(async()=>{await flowRef.act('open',threadA)})
    assert.match(flowRef.error,/切换服务失败/,'refreshing report must keep choiceError visible')
    await React.act(async()=>{await flowRef.send('hello',[],false)})
    assert.equal(sends.length,0,'refresh must not unlock failed choice')
    await React.act(async()=>{await flowRef.act('open',threadB)})
    assert.match(flowRef.error,/切换服务失败/,'switching report must keep choiceError visible')
    await React.act(async()=>{await flowRef.send('hello',[],false)})
    assert.equal(sends.length,0,'thread switch must not unlock failed choice')
    await React.act(async()=>{await flowRef.act('open',threadA)})

    // P7-FE-01 Case 4: consecutive successful saves then send uses final Max; confirmChoice clears failure.
    saveHandler=async service=>{
      persisted={...persisted,active:service.provider_id,services:persisted.services.map(p=>p.service.provider_id===service.provider_id?{...p,service}:p)}
      return persisted
    }
    await React.act(async()=>{
      const p1=flowRef.choose(mkService('openai','gpt-6','high'))
      const p2=flowRef.choose(mkService('openai','gpt-6','max'))
      await Promise.all([p1,p2])
    })
    await React.act(async()=>{await flowRef.send('hello',[],false)})
    assert.equal(sends.length,1)
    assert.equal(sends[0].persistedEffort,'max')
    assert.equal(flowRef.draft.text,'')

    // Explicit confirmChoice allows proceeding after a failed save rollback.
    saveHandler=async()=>{throw Error('暂时不可写')}
    await React.act(async()=>{await flowRef.choose(mkService('deepseek','deepseek-reasoner','high'))})
    await React.act(async()=>{flowRef.confirmChoice()})
    assert.equal(flowRef.error,'')

    // P7-FE-02: delayed model save during send locks immediately, preserves newer draft text, blocks thread switch & double send.
    gate=deferred()
    saveHandler=async service=>{
      await gate.promise
      persisted={...persisted,active:service.provider_id,services:persisted.services.map(p=>p.service.provider_id===service.provider_id?{...p,service}:p)}
      return persisted
    }
    await React.act(async()=>{
      flowRef.compose({text:'msg1'})
      void flowRef.choose(mkService('openai','gpt-6','high'))
    })
    let delayedSendP
    await React.act(async()=>{delayedSendP=flowRef.send('msg1',[],false)})
    assert.equal(flowRef.busy,true,'must lock before awaiting model save')
    // Type msg2 while waiting, attempt duplicate send, and attempt switching to thread B.
    await React.act(async()=>{
      flowRef.compose({text:'msg2'})
      await flowRef.send('msg2',[],false)
      await flowRef.act('open',threadB)
    })
    assert.equal(flowRef.doc.id,'t-a','thread switch must be blocked while sending')
    await React.act(async()=>{gate.resolve();await delayedSendP})
    assert.equal(sends.length,2,'duplicate send during delayed save must be ignored')
    assert.equal(sends[1].id,'t-a')
    assert.equal(sends[1].text,'msg1')
    assert.equal(flowRef.draft.text,'msg2','draft typed during delayed save must not be discarded')
    assert.equal(flowRef.busy,false)

    // P7-FE-02: generation disconnect while awaiting delayed save aborts send cleanly.
    gate=deferred()
    saveHandler=()=>gate.promise
    await React.act(async()=>{void flowRef.choose(mkService('openai','gpt-6','max'))})
    let disconnectSendP
    await React.act(async()=>{disconnectSendP=flowRef.send('msg2',[],false)})
    await React.act(async()=>{root.render(React.createElement(Harness,{gen:undefined}))})
    await React.act(async()=>{gate.resolve(persisted);await disconnectSendP})
    assert.equal(sends.length,2,'disconnected send must not fire report_send')

    const config=JSON.parse(readFileSync(new URL('../fixtures/templates.json',import.meta.url),'utf8'))[0].config
    const parent={number:1,job_id:'00000000-0000-4000-8000-000000000001',row_version:2}
    const resume={preset:'resume',proposal_hash:'resume-hash',snapshot:{config,parent},sources:{}}
    await t.test('resume uses its parent and new cases require prepared evidence',async()=>{
      const {renderToStaticMarkup}=await import('react-dom/server')
      const {Proposal}=await server.ssrLoadModule('/frontend/report/Proposal.tsx')
      const {currentCard,project}=await server.ssrLoadModule('/frontend/report/protocol.ts')
      function button(data,{token='valid',locked=false,busy=false,proposal=data}={}){
        const doc={hash:'head',events:[{kind:'proposal',seq:1,payload:JSON.stringify(data)}]}
        const card={hash:doc.hash,proposal,token}
        const active=!!currentCard(card,doc,project(doc.events)[0])
        const html=renderToStaticMarkup(React.createElement(Proposal,{data,flow:{card,busy},active,locked,last:true}))
        return html.match(/<button data-approve[^>]*>.*?<\/button>/s)?.[0]??assert.fail(html)
      }
      assert.match(button(resume),/继续计算/)
      assert.doesNotMatch(button(resume),/disabled|实验口径未核实/)
      for(const options of [{token:''},{busy:true},{locked:true}])assert.match(button(resume,options),/disabled/)
      for(const changed of [undefined,{...parent,row_version:0},{...parent,job_id:'invalid'},{...parent,row_version:3}]){
        assert.match(button({...resume,snapshot:{config,parent:changed}},{proposal:resume}),/disabled/)
      }
      const fresh={...resume,preset:'air-2d',snapshot:{config}}
      assert.match(button(fresh),/disabled/)
      assert.match(button(fresh),/开始计算/)
    })

    await t.test('only confirmed unconsumed approval can retry on the same proposal',async()=>{
      await React.act(async()=>{root.render(React.createElement(Harness,{gen:7}))})
      await React.act(async()=>{await flowRef.act('open',threadA)})
      const original=win.__TAURI_INTERNALS__.invoke
      const approvals=[]
      let proposal,approveHandler,reconciles=0
      win.__TAURI_INTERNALS__.invoke=async(method,args)=>{
        if(method==='report_send'){
          proposal=resume
          threadA.hash='head-'+(++threadA.seq)
          return {proposal,token:'one-shot',hash:threadA.hash}
        }
        if(method==='report_approve'){
          approvals.push(args)
          return approveHandler(args)
        }
        if(method==='report_reconcile')reconciles++
        if(method==='report_threads'&&args.action.kind==='open')return {...threadA,events:proposal?
          [{seq:threadA.seq,kind:'proposal',payload:JSON.stringify(proposal)}]:[]}
        return original(method,args)
      }
      const unconsumed=()=>({code:'approval_unconsumed',generation:7,thread_id:threadA.id,
        hash:threadA.hash,proposal_hash:resume.proposal_hash})
      const send=async()=>React.act(async()=>{await flowRef.send('继续计算',[parent],false)})
      const approve=async()=>React.act(async()=>{await flowRef.approve()})
      await send()
      const before=reconciles
      approveHandler=()=>{throw unconsumed()}
      await approve()
      assert.equal(flowRef.card.token,'one-shot')
      assert.match(flowRef.error,/稍后重试/)
      assert.equal(reconciles,before)
      approveHandler=()=>{
        proposal=undefined
        threadA.hash='accepted'
        return {job:{id:'job-1',number:1},hash:threadA.hash,proposal_hash:resume.proposal_hash}
      }
      await approve()
      await approve()
      assert.equal(approvals.length,2)
      assert.deepEqual(approvals[1],approvals[0])
      assert.equal(approvals[1].token,'one-shot')
      assert.deepEqual(accepted,[{id:'job-1',number:1}])
      for(const override of [{generation:8},{thread_id:threadB.id},{hash:'stale'},{proposal_hash:'other'},null]){
        await send()
        const sent=approvals.length,checks=reconciles
        const staleApprove=flowRef.approve
        approveHandler=()=>{throw override?{...unconsumed(),...override}:'工作区正在恢复记录，请稍后刷新状态。'}
        await approve()
        assert.equal(reconciles,checks+1)
        assert.match(flowRef.error,/核对运行历史/)
        assert.ok(!flowRef.card?.token)
        await approve()
        await React.act(async()=>{await staleApprove()})
        assert.equal(approvals.length,sent+1)
      }
      for(const change of [()=>{threadA.hash='changed'},()=>{proposal={...resume,proposal_hash:'changed'}}]){
        await send()
        approveHandler=()=>{const err=unconsumed();change();throw err}
        await approve()
        assert.ok(!flowRef.card?.token)
      }
      await send()
      const delayed=deferred()
      approveHandler=()=>delayed.promise
      let inFlight
      await React.act(async()=>{inFlight=flowRef.approve()})
      await React.act(async()=>{root.render(React.createElement(Harness,{gen:undefined}))})
      await React.act(async()=>{delayed.reject(unconsumed());await inFlight})
      assert.ok(!flowRef.card?.token)
    })
  }finally{
    await React.act(async()=>{root.unmount()})
    for(const [k,desc] of Object.entries(savedGlobals)){
      if(desc)Object.defineProperty(globalThis,k,desc)
      else delete globalThis[k]
    }
  }
})
