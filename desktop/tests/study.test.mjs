import {test} from 'node:test'
import assert from 'node:assert/strict'
import {load} from './fixtures/study_v1/server.mjs'
import {fixtures} from './fixtures/study_v1/mock.mjs'

const P=await load('study/projection.ts')
const S=await load('study/state.ts')
const Q=await load('study/QuickDesign.tsx')
const O=await load('study/Optimization.tsx')
const {TopBar}=await load('TopBar.tsx')
const {submissionSource}=await load('workbench/historyState.ts')
const {caps,seed,q,view,rows,points,base,load:locked,pick,snap,job}=fixtures()
const defaults=caps.defaults

test('all three tabs are direct and idempotent from each shell and the inspection overlay',()=>{
  for(const mode of ['report','workbench','study','inspection']){
    const actual=[]
    const bar=TopBar({mode,change:next=>actual.push(next)})
    const children=bar.props.children[1].props.children
    assert.deepEqual(children.map(b=>b.props['data-mode']),['report','workbench','study'])
    children.forEach(b=>{
      assert.equal(b.props['aria-pressed'],mode===b.props['data-mode'])
      b.props.onClick()
    })
    assert.deepEqual(actual,['report','workbench','study'].filter(k=>k!==mode))
  }
})
test('late load and second edit retain the draft, immutable origin excludes baseline and token',()=>{
  const before={workspace:'a',generation:8,revision:3,editing:false,ticket:5,active:true}
  S.checkLoad(before,before,pick,locked)
  for(const patch of [{workspace:'b'},{generation:9},{revision:4},{editing:true},{ticket:6},{active:false}])
    assert.throws(()=>S.checkLoad(before,{...before,...patch},pick,locked))
  assert.throws(()=>S.checkLoad(before,before,{...pick,variant:'rounded'},locked))
  assert.deepEqual(submissionSource({...locked.source,baseline:base.config},base.config),locked.source)
})
test('seq is local to a job and generation, last_seq can stay constant, only settled closes a flight',()=>{
  const frame=(patch={},generation=9)=>({type:'frame',generation,job,value:{...snap,...patch}})
  const first=S.reducer({...S.initial,generation:9},frame())
  for(const e of [frame(),frame({seq:0}),frame({seq:2},8),frame({seq:2,job:{...job,job_id:'different'}}),
    frame({seq:2,job:{...job,request_id:'different'}})])assert.equal(S.reducer(first,e),first)
  const second=S.reducer(first,frame({seq:2,state:'lost'}))
  assert.equal(second.snap.state,'lost')
  const last=S.reducer(second,frame({seq:3,settled:true,state:'completed'}))
  assert.equal(S.reducer(last,frame({seq:4})),last)
  assert.equal(S.reducer(last,{type:'reset',generation:10}).snap,undefined)
})
test('resume requires a verified paused optimization head and exact evidence reference',()=>{
  const paused={...view,attempt_state:'paused',can_resume:true}
  assert.equal(P.canResume(paused),true)
  for(const item of [{...view.item,integrity:'invalid'},{...view.item,family:'quick'},
    {...view.item,head:{...view.ref,evidence_sha256:'c'.repeat(64)}}])assert.equal(P.canResume({...paused,item}),false)
  assert.equal(P.canUse({...view,partial:true}),false)
})
test('Quick round trip, exclusive targets and cell modes, no second pressure conversion',()=>{
  const c={...Q.caseInput(defaults,1,seed),Q_W:'500',dp_hot:'5',dp_cold:'3'}
  const r={...Q.quickInput(defaults),max_span_m:'0.2',max_length_m:'0.3'}
  assert.deepEqual(Q.quickTask(r,[c],caps,null),q.request.task)
  const fixed=Q.quickTask({...r,mode:'fixed',L_cell_mm:'6',t_wall_mm:'.4',refine:'1'},
    [{...c,target:'dT_hot_K',dT_hot_K:'30'}],caps,seed.base_sha256)
  assert.equal(fixed.refine,false)
  assert.equal('nodes' in fixed,false)
  assert.deepEqual([fixed.cases[0].Q_W,fixed.cases[0].dT_hot_K],[null,30])
  assert.throws(()=>Q.quickTask(r,[c,c],caps,null),/重复/)
  assert.throws(()=>Q.quickTask(r,[{...c,Q_W:''}],caps,null),/换热量/)
  assert.throws(()=>Q.quickTask({...r,port:'shanghai_staggered',arrangement:'counter'},[c],caps,null),/交叉流/)
  assert.throws(()=>Q.quickTask({...r,L_nodes:'1e500'},[c],caps,null))
})
test('global ranking uses row key and rank, leaves invalid and rejected values out',()=>{
  const r=[{...rows[0],mass_kg:0},rows[1],rows[3],rows.at(-1)]
  assert.equal(P.rankRows(r,'mass')[0].key.index,rows[3].key.index)
  assert.equal(P.rankRows(r,'mass',true)[0].key.index,rows[1].key.index)
  assert.equal(P.quickValue(r[0],'mass'),null)
  assert.equal(P.quickValue({...r[0],dp_hot_frac:NaN},'dp_hot'),null)
  assert.equal(P.sameKey(rows[0].key,rows[1].key),false)
})
test('parametric constraints, variables, goals and caps are discriminated from continuous fields',()=>{
  const r={...O.optimizationInput(defaults),topology:'Gyroid',port:'full_open',vary_L_dom_m:'1',vary_H_dom_m:'1',
    L_dom_m_min:'.1',L_dom_m_max:'.2',H_dom_m_min:'.03',H_dom_m_max:'.05'}
  const c={...O.conditionInput(seed,'工况甲'),dP_A_max_Pa:'1000',dP_B_max_Pa:'2000'}
  assert.deepEqual(O.optimizationTask(r,[c],base,caps),view.input)
  for(const goal of ['min_mass','min_volume']){
    assert.throws(()=>O.optimizationTask({...r,goal},[c],base,caps),/换热下限/)
    assert.equal(O.optimizationTask({...r,goal},[{...c,Q_min_W:'100'}],base,caps).search.method,'qlognei')
  }
  assert.throws(()=>O.optimizationTask({...r,custom:'1'},[c,{...c,condition_id:'工况乙',Q_min_W:'300'}],base,caps),/同时/)
  const disabled=structuredClone(caps)
  disabled.features.bo={enabled:false,reason_zh:'没有优化库'}
  assert.throws(()=>O.optimizationTask(r,[c],base,disabled),/没有优化库/)
  const field={...r,kind:'continuous',method:'sobol',n_ctrl_x:'4',n_ctrl_y:'2',n_ctrl_z:'3',spline_order:'1',
    symmetric_y:'1',L_min:'3',L_max:'9',t_min:'.3',t_max:'.6'}
  const xyz=O.optimizationTask(field,[c],base,disabled)
  assert.equal(xyz.field_spec.n_ctrl_z,3)
  assert.equal(xyz.mass_requirements,null)
  const xy=structuredClone(base)
  xy.config.solver.Nz=1
  assert.equal('n_ctrl_z' in O.optimizationTask(field,[c],xy,disabled).field_spec,false)
  assert.throws(()=>O.optimizationTask({...field,goal:'min_volume'},[c],base,caps))
  assert.throws(()=>O.optimizationTask({...field,n_ctrl_y:'33'},[c],base,caps))
})
test('SVG uses evidence layers without joining gaps, preserves exact overlapping designs',()=>{
  const raw=P.projectDots(points,'raw'),fine=P.projectDots(points,'fine')
  assert.equal(fine[3].xy,null)
  assert.equal(fine[2].flipped,true)
  assert.equal(P.chartLayout([],[],480,220),null)
  const plot=P.chartLayout(raw,[7,2,9,4],565,210)
  assert.equal(plot.lines.length,1)
  assert.deepEqual(plot.lookup.get(2).group,[2,5])
  assert.equal(plot.lookup.get(5).cx,plot.lookup.get(2).cx)
  assert.equal(plot.lookup.has(9),false)
  assert.equal(P.chartLayout(raw.filter(p=>p.index!==2),[7,2,4],600,200).lines.length,0)
})
test('the displayed evidence layer cannot silently select a different grid or variant',()=>{
  const choices=[pick,{...pick,variant:'rounded'},{...pick,variant:'rounded',grid:'fine'}].map(pick=>({pick}))
  assert.deepEqual(['raw','rounded','fine'].map(layer=>P.choiceForLayer(choices,layer,false)),[0,1,2])
  assert.equal(P.choiceForLayer(choices.slice(0,1),'fine',false),-1)
  assert.equal(P.choiceForLayer([{pick:{...pick,variant:'field'}}],'raw',true),0)
  assert.equal(P.choiceForLayer(choices,'raw',true),-1)
})
test('tooltip stays inside the plot and excludes the active marker and extreme values stay finite in labels',()=>{
  for(const width of [260,592,612,900])for(const x of [20,width/2,width-20]){
    const point={cx:x,cy:80}
    const box=P.tooltipPosition(point,[point],width,180)
    assert.ok(box.left>0&&box.left+box.width<=width&&box.top>0&&box.top+104<=180)
    assert.ok(x+13<box.left||x-13>box.left+box.width)
  }
  assert.doesNotMatch(P.format(Number.MAX_VALUE,3),/Infinity/)
})
test('single point, all negative and infeasible, extremes and full point budget have finite SVG coordinates',()=>{
  for(const values of [[1],[-30,-1,-24],[-Number.MAX_VALUE,0,Number.MAX_VALUE],Array.from({length:1024},(_,i)=>i-512)]){
    const dots=values.map((x,index)=>({index,xy:{x,y:-x},feasible:false}))
    const layout=P.chartLayout(dots,[],590,190)
    assert.equal(layout.dots.length,values.length)
    for(const d of layout.dots)assert.ok(Number.isFinite(d.cx)&&Number.isFinite(d.cy)&&d.cx>=85&&d.cx<590&&d.cy>=19&&d.cy<190)
  }
})

test('layer qualification, front and accessible labels follow each measured layer',async()=>{
  const {pointLabel}=await load('study/ParetoChart.tsx')
  const yes={feasible:true,formal_eligible:true,exploration_eligible:false,front:true,formal_front:true}
  const no={feasible:false,formal_eligible:false,exploration_eligible:false,front:false,formal_front:false}
  const dot={...points[2],layers:{raw:yes,rounded:no,fine:null},fine:null}
  const label=layer=>pointLabel(P.projectDots([dot],layer)[0])
  assert.match(label('raw'),/^可行 · 正式前沿 · 正式资格/)
  assert.equal(label('rounded'),'不可行 · 已复核 · 翻转')
  assert.equal(label('fine'),'此层无有效值')
  dot.layers={raw:no,rounded:{...yes,front:false,formal_front:false},fine:no}
  dot.fine={x:2,y:5}
  assert.match(label('rounded'),/^可行 · 正式资格/)
  assert.doesNotMatch(label('rounded'),/前沿/)
  assert.match(label('fine'),/^不可行/)
  for(const mode of ['min_mass','min_volume'])for(const layer of ['raw','rounded','fine']){
    assert.deepEqual(P.frontOrder({...view,item:{...view.item,mode}},layer),[])
  }
  assert.deepEqual(P.frontOrder(view,'rounded'),[])
  assert.deepEqual(P.frontOrder(view,'fine'),view.verified_order)
})

test('limits keep units and native residuals retain sign, zero and missing values across conditions',async()=>{
  const {renderToStaticMarkup}=await import('react-dom/server')
  const {MetricList,EvidenceList}=await load('study/StudyWorkspace.tsx')
  for(const [unit,limit,residual,shown] of [['Pa',2900,0.0322884007,'0.032288'],['W',100,-2.37982355,'-2.3798'],['Pa',100,0,'0'],['W',10,null,'无有效值']]){
    const markup=renderToStaticMarkup(MetricList({items:[{unit,limit,residual,value:0}]}))
    assert.ok(markup.includes('限值 '+limit+' '+unit+' · 相对约束残差（无量纲）'+shown+'</small>'),markup)
  }
  const items=['甲','乙'].map((condition_id,i)=>({condition_id,grid:'coarse',variant:'rounded',eligible:false,reasons_zh:[],
    metrics:[{unit:i?'W':'Pa',limit:i?100:2900,residual:i?-2.38:0.0323,value:i?338:2993}]}))
  const multi=renderToStaticMarkup(EvidenceList({items}))
  assert.match(multi,/工况 甲.*2900 Pa.*无量纲）0.0323.*工况 乙.*100 W.*无量纲）-2.38/)
})

test('history keeps a damaged label out of the React tree',async()=>{
  const {renderToStaticMarkup}=await import('react-dom/server')
  const {StudyHistory}=await load('study/StudyHistory.tsx')
  const items=[view.item,{...view.item,study_id:job.job_id,state:'bad-state',label_zh:{},integrity:'invalid'}]
  const markup=renderToStaticMarkup(StudyHistory({study:{reading:{},state:{list:{items}}},close(){}}))
  assert.ok(markup.includes('损坏的研究记录')&&markup.includes('证据损坏，已隔离')&&markup.includes(view.item.label_zh))
})

test('study caps never storm on externalBusy flips, coalesces in-flight per generation, and normalizes method names',async()=>{
  // Initial startup refreshes once; model switch or history open (externalBusy flips while idle) adds 0 calls.
  assert.deepEqual(S.decideCapsRefresh({gen:0,visible:false,externalBusy:false},{gen:4,visible:false,externalBusy:false}),{refresh:true,recover:true,force:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:false},{gen:4,visible:false,externalBusy:true},'idle'),{refresh:false,recover:false,force:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:true},{gen:4,visible:false,externalBusy:false},'idle'),{refresh:false,recover:false,force:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:true,externalBusy:false},{gen:4,visible:false,externalBusy:false},'idle'),{refresh:false,recover:false,force:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:false},{gen:4,visible:true,externalBusy:false},'idle'),{refresh:true,recover:true,force:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:true,externalBusy:true},{gen:4,visible:true,externalBusy:false},'idle'),{refresh:false,recover:false,force:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:true,externalBusy:true},{gen:4,visible:true,externalBusy:false},'run'),{refresh:true,recover:false,force:false})
  // Hidden study with non-idle owner or in-flight caps across busy->idle still refreshes so Workbench nTop unlocks.
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:true},{gen:4,visible:false,externalBusy:false},'run'),{refresh:true,recover:false,force:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:true},{gen:4,visible:false,externalBusy:false},undefined,true),{refresh:true,recover:false,force:true})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:false},{gen:5,visible:false,externalBusy:false},'idle'),{refresh:true,recover:true,force:false})

  // Coalescer merges concurrent same-generation caps calls, upgrades recover flag, and inherits recover on force.
  const coalescer=S.createCapsCoalescer()
  let rpcCount=0,release,recovered=false
  const p1=coalescer.run(4,false,false,async(_,shouldRecover)=>{
    rpcCount++
    await new Promise(r=>{release=r})
    recovered=shouldRecover()
    return 'ok'
  })
  assert.equal(coalescer.pending(4),true)
  const p2=coalescer.run(4,true,false,async()=>{rpcCount++;return 'dup'})
  assert.equal(p1,p2)
  assert.equal(rpcCount,1)
  let forcedRecover=false
  const p3=coalescer.run(4,false,true,async(_,shouldRecover)=>{forcedRecover=shouldRecover();return 'forced'})
  assert.equal(await p3,'forced')
  assert.equal(forcedRecover,true)
  release()
  assert.equal(await p1,'ok')
  assert.equal(recovered,true)
  assert.equal(coalescer.pending(4),false)

  // Adaptive poll delay tightens fast ephemeral preview/seed/load polls and keeps backoff fallback.
  assert.deepEqual([0,1,2,3,4].map(n=>S.pollDelayMs('preview',true,n)),[40,80,150,300,300])
  assert.equal(S.pollDelayMs('parametric',true,0),350)
  assert.equal(S.pollDelayMs('parametric',false,0),1000)

  // Normalized BO acquisition display labels.
  assert.deepEqual([P.methods.qlognehvi,P.methods.qlognei,P.methods.sobol],['qLogNEHVI','qLogNEI','Sobol 采样'])

  // Progressive pagination preserves selection on continuation pages and clears it on a fresh open.
  const first=S.reducer({...S.initial,generation:9},{type:'view',generation:9,tab:'optimization',openSeq:1,view,loadingRows:true,continuation:false})
  assert.equal(first.optimization.loadingRows,true)
  const withSelection=S.reducer(first,{type:'select',generation:9,tab:'optimization',openSeq:1,ref:view.projection_ref,key:rows[0].key})
  const done=S.reducer(withSelection,{type:'view',generation:9,tab:'optimization',openSeq:1,view,loadingRows:false,continuation:true})
  assert.equal(done.optimization.loadingRows,false)
  assert.equal(done.optimization.selected,rows[0].key)
  const reopened=S.reducer(done,{type:'view',generation:9,tab:'optimization',openSeq:2,view,loadingRows:false,continuation:false})
  assert.equal(reopened.optimization.selected,undefined)
})

test('useStudy merges detail on current reading without reverting pages, blocks stale attempt clicks, and refreshes hidden non-idle caps',async()=>{
  const React=await import('react')
  const {createRoot}=await import('react-dom/client')
  const {connect}=await import('./fixtures/study_v1/server.mjs')
  const {fixtures}=await import('./fixtures/study_v1/mock.mjs')
  const fx=fixtures()
  const ok=data=>({v:1,ok:true,data})
  const err=(code,message_zh,current_revision=null)=>({v:1,ok:false,error:{code,message_zh,field:null,retryable:false,current_revision}})

  // Minimal DOM environment for React 19 hook mounting.
  const prevGlobals={
    IS_REACT_ACT_ENVIRONMENT:globalThis.IS_REACT_ACT_ENVIRONMENT,
    HTMLElement:globalThis.HTMLElement,Element:globalThis.Element,Node:globalThis.Node,
    HTMLIFrameElement:globalThis.HTMLIFrameElement,sessionStorage:globalThis.sessionStorage
  }
  const prevDoc=globalThis.document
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
  const doc={nodeType:9,defaultView:globalThis,documentElement:null,activeElement:null,
    createElement:t=>Object.assign(new FakeNode(t.toUpperCase()),{ownerDocument:doc}),
    createTextNode:s=>({nodeType:3,nodeValue:s,ownerDocument:doc}),addEventListener(){},removeEventListener(){}}
  doc.documentElement=doc.createElement('html')
  const store=new Map()
  globalThis.document=doc
  globalThis.HTMLElement=FakeNode;globalThis.Element=FakeNode;globalThis.Node=FakeNode;globalThis.HTMLIFrameElement=class extends FakeNode{}
  globalThis.sessionStorage={getItem:k=>store.get(k)??null,setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)}

  const makeRows=(ref,n)=>Array.from({length:n},(_,i)=>({...fx.rows[0],key:{...fx.rows[0].key,ref,index:i},label_zh:'构型 '+i}))
  const ref4444={...fx.ref,attempt_id:'44444444-4444-4444-8444-444444444444'}
  const ref5555={...fx.ref,attempt_id:'55555555-5555-4555-8555-555555555555'}
  const rows4444=makeRows(ref4444,60),rows5555=makeRows(ref5555,10)
  const pageView=(ref,items,next_cursor,total=60)=>({
    ...fx.view,attempt_id:ref.attempt_id,ref,projection_ref:ref,
    item:{...fx.view.item,head:ref,last_attempt_id:ref.attempt_id},
    points:[],counts:{...fx.view.counts,total},rows:{items,next_cursor}
  })

  const deferred=()=>{let resolve,reject;const promise=new Promise((res,rej)=>{resolve=res;reject=rej});return {promise,resolve,reject}}
  let handler
  await connect((method,args)=>handler(method,args),31)

  let apiRef
  function Harness({visible,externalBusy,generation=31}){
    apiRef=S.useStudy({workspace_id:'study-test',generation},visible,externalBusy)
    return null
  }
  const container=doc.createElement('div')
  const root=createRoot(container)

  try{
    // 1. Page 2 arrives BEFORE detail, then detail arrives -> keeps 60 rows & loadingRows=false.
    let capsOwner='idle',detailCalls=0
    let p2Gate=deferred(),detailGate=deferred()
    const cursor='e'.repeat(64)
    handler=async(_m,{request:r})=>{
      if(r.op==='caps')return ok({...fx.caps,owner:capsOwner})
      if(r.op==='list')return ok({items:[],next_cursor:null})
      if(r.op==='open'&&!r.cursor)return ok(pageView(ref4444,rows4444.slice(0,50),cursor,60))
      if(r.op==='open'&&r.cursor)return p2Gate.promise
      if(r.op==='detail'){detailCalls++;return detailGate.promise}
      return ok(null)
    }
    await React.act(async()=>{root.render(React.createElement(Harness,{visible:true,externalBusy:false}))})
    let openP
    await React.act(async()=>{openP=apiRef.open(fx.view.item,ref4444.attempt_id)})
    assert.equal(apiRef.reading.view.rows.items.length,50)
    assert.equal(apiRef.reading.loadingRows,true)

    let selP
    await React.act(async()=>{selP=apiRef.select(rows4444[7].key)})
    assert.equal(apiRef.reading.selected.index,7)
    await React.act(async()=>{p2Gate.resolve(ok(pageView(ref4444,rows4444.slice(50,60),null,60)));await openP})
    assert.equal(apiRef.reading.view.rows.items.length,60)
    assert.equal(apiRef.reading.loadingRows,false)
    await React.act(async()=>{detailGate.resolve(ok({...fx.detail,row:rows4444[7]}));await selP})
    assert.equal(apiRef.reading.view.rows.items.length,60,'late detail must not revert view to 50 rows')
    assert.equal(apiRef.reading.loadingRows,false,'late detail must not restore loadingRows=true')
    assert.equal(apiRef.reading.detail.row.key.index,7)

    // 2. Detail arrives BEFORE page 2 -> both detail and 60 rows preserved.
    p2Gate=deferred();detailGate=deferred()
    await React.act(async()=>{openP=apiRef.open(fx.view.item,ref4444.attempt_id)})
    await React.act(async()=>{selP=apiRef.select(rows4444[7].key)})
    await React.act(async()=>{detailGate.resolve(ok({...fx.detail,row:rows4444[7]}));await selP})
    assert.equal(apiRef.reading.detail.row.key.index,7)
    assert.equal(apiRef.reading.loadingRows,true)
    await React.act(async()=>{p2Gate.resolve(ok(pageView(ref4444,rows4444.slice(50,60),null,60)));await openP})
    assert.equal(apiRef.reading.view.rows.items.length,60)
    assert.equal(apiRef.reading.loadingRows,false)
    assert.equal(apiRef.reading.detail.row.key.index,7)

    // 3. Detail FAILS after page 2 arrives -> keeps 60 rows & loadingRows=false.
    p2Gate=deferred();detailGate=deferred()
    await React.act(async()=>{openP=apiRef.open(fx.view.item,ref4444.attempt_id)})
    await React.act(async()=>{selP=apiRef.select(rows4444[7].key)})
    await React.act(async()=>{p2Gate.resolve(ok(pageView(ref4444,rows4444.slice(50,60),null,60)));await openP})
    await React.act(async()=>{detailGate.resolve(err('io','详情读取失败'));await selP})
    assert.equal(apiRef.reading.view.rows.items.length,60)
    assert.equal(apiRef.reading.loadingRows,false)
    assert.equal(apiRef.reading.selected,undefined)
    assert.match(apiRef.state.error,/详情读取失败/)

    // 4. Page 2 fails with evidence_invalid, then detail also returns evidence_invalid (or resolves) -> view stays cleared!
    p2Gate=deferred();detailGate=deferred()
    await React.act(async()=>{openP=apiRef.open(fx.view.item,ref4444.attempt_id)})
    await React.act(async()=>{selP=apiRef.select(rows4444[7].key)})
    await React.act(async()=>{p2Gate.resolve(err('evidence_invalid','证据已损坏'));await openP})
    assert.equal(apiRef.reading.view,undefined,'evidence_invalid must clear partial view')
    await React.act(async()=>{detailGate.resolve(err('evidence_invalid','详情证据已损坏'));await selP})
    assert.equal(apiRef.reading.view,undefined,'late detail error must never restore cleared view')

    // 5. Attempt switch 4444 -> 5555: clicking old 4444 row during open is blocked, and prior in-flight 4444 detail is dropped.
    const open5555Gate=deferred()
    detailGate=deferred()
    handler=async(_m,{request:r})=>{
      if(r.op==='caps')return ok({...fx.caps,owner:capsOwner})
      if(r.op==='open'&&r.attempt_id===ref4444.attempt_id)return ok(pageView(ref4444,rows4444.slice(0,10),null,10))
      if(r.op==='open'&&r.attempt_id===ref5555.attempt_id)return open5555Gate.promise
      if(r.op==='detail'){detailCalls++;return detailGate.promise}
      return ok(null)
    }
    await React.act(async()=>{await apiRef.open(fx.view.item,ref4444.attempt_id)})
    assert.equal(apiRef.reading.view.attempt_id,ref4444.attempt_id)
    const beforeCalls=detailCalls
    await React.act(async()=>{selP=apiRef.select(rows4444[2].key)})
    assert.equal(detailCalls,beforeCalls+1)
    let open5555P
    await React.act(async()=>{open5555P=apiRef.open(fx.view.item,ref5555.attempt_id)})
    assert.equal(apiRef.state.opening,true)
    // Clicking old 4444 row while 5555 is opening must be ignored and must not emit a detail RPC.
    await React.act(async()=>{await apiRef.select(rows4444[3].key)})
    assert.equal(detailCalls,beforeCalls+1,'clicks during opening must not request old-attempt detail')
    await React.act(async()=>{open5555Gate.resolve(ok(pageView(ref5555,rows5555,null,10)));await open5555P})
    assert.equal(apiRef.reading.view.attempt_id,ref5555.attempt_id)
    await React.act(async()=>{detailGate.resolve(ok({...fx.detail,row:rows4444[2]}));await selP})
    assert.equal(apiRef.reading.view.attempt_id,ref5555.attempt_id,'late 4444 detail must not overwrite 5555')
    assert.equal(apiRef.reading.detail,undefined)

    // 6. P7-FE-06: switching tab during partial load clears zombie loadingRows, and stale_revision retry failure clears partial view.
    p2Gate=deferred()
    handler=async(_m,{request:r})=>{
      if(r.op==='caps')return ok({...fx.caps,owner:capsOwner})
      if(r.op==='open'&&!r.cursor)return ok(pageView(ref4444,rows4444.slice(0,50),cursor,60))
      if(r.op==='open'&&r.cursor)return p2Gate.promise
      return ok(null)
    }
    await React.act(async()=>{openP=apiRef.open(fx.view.item,ref4444.attempt_id)})
    assert.equal(apiRef.reading.loadingRows,true)
    await React.act(async()=>{apiRef.switchTab('quick')})
    await React.act(async()=>{apiRef.switchTab('optimization')})
    assert.equal(apiRef.reading.view,undefined,'cancelled partial load must clear zombie loadingRows')
    assert.equal(apiRef.reading.loadingRows,undefined)
    p2Gate.resolve(ok(pageView(ref4444,rows4444.slice(50,60),null,60)))
    await openP

    // stale_revision on page 2 followed by page 1 failure on rev 5 must leave no zombie loadingRows.
    handler=async(_m,{request:r})=>{
      if(r.op==='caps')return ok({...fx.caps,owner:capsOwner})
      if(r.op==='open'&&r.revision===4&&!r.cursor)return ok(pageView(ref4444,rows4444.slice(0,50),cursor,60))
      if(r.op==='open'&&r.revision===4&&r.cursor)return err('stale_revision','版本已更新',5)
      if(r.op==='open'&&r.revision===5)return err('io','新版读取失败')
      return ok(null)
    }
    await React.act(async()=>{await apiRef.open(fx.view.item,ref4444.attempt_id)})
    assert.equal(apiRef.reading.view,undefined)
    assert.equal(apiRef.reading.loadingRows,undefined)
    assert.match(apiRef.state.error,/新版读取失败/)

    // 6b. P7-FE-03/06 P2: detail error preserved across continuation page, detail evidence_invalid isolates view, and failed attempt switch clears prior partial view.
    p2Gate=deferred()
    handler=async(_m,{request:r})=>{
      if(r.op==='caps')return ok({...fx.caps,owner:capsOwner})
      if(r.op==='open'&&!r.cursor)return ok(pageView(ref4444,rows4444.slice(0,50),cursor,60))
      if(r.op==='open'&&r.cursor)return p2Gate.promise
      if(r.op==='detail')return err('io','详情读取失败')
      return ok(null)
    }
    await React.act(async()=>{openP=apiRef.open(fx.view.item,ref4444.attempt_id)})
    assert.equal(apiRef.reading.loadingRows,true)
    await React.act(async()=>{await apiRef.select(rows4444[2].key)})
    assert.match(apiRef.state.error,/详情读取失败/)
    await React.act(async()=>{p2Gate.resolve(ok(pageView(ref4444,rows4444.slice(50,60),null,60)));await openP})
    assert.equal(apiRef.reading.view.rows.items.length,60)
    assert.match(apiRef.state.error,/详情读取失败/,'continuation page must preserve detail error')

    // detail returning evidence_invalid isolates the view immediately.
    handler=async(_m,{request:r})=>{
      if(r.op==='caps')return ok({...fx.caps,owner:capsOwner})
      if(r.op==='detail')return err('evidence_invalid','候选证据损坏')
      return ok(null)
    }
    await React.act(async()=>{await apiRef.select(rows4444[2].key)})
    assert.equal(apiRef.reading.view,undefined,'detail evidence_invalid must isolate view')
    assert.match(apiRef.state.error,/候选证据损坏/)

    // Switching from partial 50/60 attempt 4444 to attempt 5555 whose first page fails with not_ready clears 4444 partial rows.
    p2Gate=deferred()
    handler=async(_m,{request:r})=>{
      if(r.op==='caps')return ok({...fx.caps,owner:capsOwner})
      if(r.op==='open'&&r.attempt_id===ref4444.attempt_id&&!r.cursor)return ok(pageView(ref4444,rows4444.slice(0,50),cursor,60))
      if(r.op==='open'&&r.attempt_id===ref4444.attempt_id&&r.cursor)return p2Gate.promise
      if(r.op==='open'&&r.attempt_id===ref5555.attempt_id)return err('not_ready','尝试未就绪')
      return ok(null)
    }
    await React.act(async()=>{openP=apiRef.open(fx.view.item,ref4444.attempt_id)})
    assert.equal(apiRef.reading.loadingRows,true)
    await React.act(async()=>{await apiRef.open(fx.view.item,ref5555.attempt_id)})
    assert.equal(apiRef.reading.view,undefined,'failed attempt switch must clear prior partial view')
    assert.equal(apiRef.reading.loadingRows,undefined)
    assert.match(apiRef.state.error,/尝试未就绪/)
    p2Gate.resolve(ok(pageView(ref4444,rows4444.slice(50,60),null,60)))
    await openP

    // Opening a quick-design record (cross-family) while optimization has partial 50/60 rows clears optimization's cancelled partial view.
    p2Gate=deferred()
    const quickItem={...fx.view.item,study_id:'11111111-1111-4111-8111-111111111111',family:'quick',kind:'quick_design'}
    handler=async(_m,{request:r})=>{
      if(r.op==='caps')return ok({...fx.caps,owner:capsOwner})
      if(r.op==='open'&&r.study_id===ref4444.study_id&&!r.cursor)return ok(pageView(ref4444,rows4444.slice(0,50),cursor,60))
      if(r.op==='open'&&r.study_id===ref4444.study_id&&r.cursor)return p2Gate.promise
      if(r.op==='open'&&r.study_id===quickItem.study_id)return err('not_ready','快速选型未就绪')
      return ok(null)
    }
    await React.act(async()=>{openP=apiRef.open(fx.view.item,ref4444.attempt_id)})
    assert.equal(apiRef.state.optimization.loadingRows,true)
    await React.act(async()=>{await apiRef.open(quickItem)})
    assert.equal(apiRef.state.optimization.view,undefined,'cross-family open must clear prior tab partial view')
    assert.equal(apiRef.state.optimization.loadingRows,undefined)
    p2Gate.resolve(ok(pageView(ref4444,rows4444.slice(50,60),null,60)))
    await openP

    // 7. P7-FE-05: hidden study with owner='run' refreshes caps on externalBusy true->false so blocked unlocks.
    capsOwner='run'
    let capsCalls=0
    handler=async(_m,{request:r})=>{
      if(r.op==='caps'){capsCalls++;return ok({...fx.caps,owner:capsOwner})}
      return ok({items:[],next_cursor:null})
    }
    await React.act(async()=>{root.render(React.createElement(Harness,{visible:false,externalBusy:true}))})
    await React.act(async()=>{root.render(React.createElement(Harness,{visible:true,externalBusy:true}))})
    assert.equal(apiRef.state.caps.owner,'run')
    assert.equal(apiRef.blocked,true)
    await React.act(async()=>{root.render(React.createElement(Harness,{visible:false,externalBusy:true}))})
    capsOwner='idle'
    const beforeCaps=capsCalls
    await React.act(async()=>{root.render(React.createElement(Harness,{visible:false,externalBusy:false}))})
    assert.equal(capsCalls,beforeCaps+1,'hidden non-idle study must refresh caps when workbench becomes idle')
    assert.equal(apiRef.state.caps.owner,'idle')
    assert.equal(apiRef.blocked,false)

    const held=deferred(),lookups=[],requests=[]
    const context={preview:fx.preview,mode:'remote',target:fx.check.target,profile_id:fx.checking.profile_id}
    const build={...context,kind:'ntop_build',check:fx.check,transfer:fx.check.transfer_sha256}
    for(const [phase,releaseAt] of [['failed',3],['cancelled',3],['completed',3],['failed',6]]){
      let refresh=0,posts=0,frame
      const checked=deferred()
      handler=async(method,{request:r})=>{
        if(method==='ntop_build'){
          posts++
          frame={...fx.snap,actions:['cancel'],kind:'ntop_build',job:{...fx.job,request_id:r.request_id},original_request_id:r.request_id,seq:1}
          return ok(frame)
        }
        if(r.op==='status')return ok({...frame,actions:[],seq:2,state:phase,settled:true,
          error:phase==='failed'?{code:'submit_unknown',message_zh:'待核对'}:null,
          result:phase==='completed'?{type:'ntop_build',value:{...fx.build,request_id:frame.original_request_id}}:null})
        if(r.op==='caps'){
          if(++refresh===Math.min(releaseAt,5))checked.resolve()
          return ok({...fx.caps,active:null,owner:refresh<releaseAt?'study':'idle',ntop_build_v1:{
            ...fx.caps.ntop_build_v1,pending:phase==='failed',pending_request_ids:phase==='failed'?[frame.original_request_id]:[]}})
        }
        throw Error('unexpected recovery call '+method+' '+r.op+' '+posts)
      }
      await React.act(async()=>{
        if(phase==='completed')assert.equal((await apiRef.run(build)).type,'ntop_build')
        else await assert.rejects(apiRef.run(build),e=>e.issue?.code===(phase==='failed'?'submit_unknown':'cancelled'))
      })
      assert.equal(apiRef.blocked,true)
      await React.act(async()=>{
        let timer
        try{await Promise.race([checked.promise,new Promise(resolve=>{timer=setTimeout(resolve,3000)})])}
        finally{clearTimeout(timer)}
      })
      if(releaseAt>5){
        assert.equal(refresh,5)
        assert.equal(apiRef.blocked,true)
        await React.act(async()=>{await apiRef.refreshCaps()})
      }
      assert.equal(apiRef.blocked,false)
      assert.equal(refresh,releaseAt)
      assert.equal(posts,1)
      if(phase==='failed')assert.deepEqual(apiRef.pendingBuilds,[frame.original_request_id])
      await React.act(async()=>{apiRef.recovery(frame.original_request_id)})
    }
    // Hold a privileged submit across reconnect. Only the new generation may report its outcome.
    handler=async(method,{request:r})=>{
      if(method==='ntop_build'){requests.push(r);return held.promise}
      if(r.op==='lookup'){lookups.push(r.request_id);return ok(null)}
      if(r.op==='caps')return ok({...fx.caps,owner:'idle',active:null,ntop_build_v1:{
        ...fx.caps.ntop_build_v1,pending:true,pending_request_ids:[requests[0].request_id]}})
      throw Error('Unexpected operation '+method)
    }
    let oldBuild
    await React.act(async()=>{
      await assert.rejects(apiRef.run({...build,transfer:undefined}))
      oldBuild=apiRef.run(build)
      await assert.rejects(apiRef.run(build))
    })
    assert.equal(requests.length,1)
    const id=requests[0].request_id
    await connect((method,args)=>handler(method,args),32)
    await React.act(async()=>{root.render(React.createElement(Harness,{visible:false,externalBusy:false,generation:32}))})
    assert.deepEqual(lookups,[id])
    assert.deepEqual(apiRef.pendingBuilds,[id])
    await React.act(async()=>{
      held.resolve(ok({...fx.snap,kind:'ntop_build',job:{...fx.job,request_id:id},original_request_id:id,actions:[],
        state:'completed',settled:true,result:{type:'ntop_build',value:{...fx.build,request_id:id}}}))
      await assert.rejects(oldBuild,/会话已失效/)
    })
    assert.equal(apiRef.state.generation,32)
    assert.equal(apiRef.state.snap,undefined)
    assert.deepEqual(apiRef.pendingBuilds,[id])
    assert.equal(apiRef.busy,false)
  }finally{
    await React.act(async()=>{root.unmount()})
    globalThis.document=prevDoc
    for(const [k,v] of Object.entries(prevGlobals)){
      if(v===undefined)delete globalThis[k]
      else globalThis[k]=v
    }
  }
})

test('Quick uses server versions and all four fluid choices, full 3D binds the current template',()=>{
  const r={...Q.quickInput(defaults),mode:'full_3d',envelopes:'.06 .03 .03;.08 .03 .03',coarse:'8 6 4',fine:'16 12 8'}
  const c={...Q.caseInput(defaults,1,seed),Q_W:'500',dp_hot:'5',dp_cold:'3'}
  for(const hot_fluid of defaults.quick_fluids)for(const cold_fluid of defaults.quick_fluids){
    const t=Q.quickTask(r,[{...c,hot_fluid,cold_fluid}],caps,null,base)
    assert.deepEqual([t.cases[0].hot_fluid,t.cases[0].cold_fluid],[hot_fluid,cold_fluid])
    for(const key of ['desktop_hx_v1','resources_sha256','parameter_version'])assert.equal(t[key],defaults[key])
    assert.equal(t.evaluation,'full_3d')
    assert.equal(t.template_config,base.config)
    assert.deepEqual(t.coarse_grid,[8,6,4])
    assert.deepEqual(t.envelopes_m,[[.06,.03,.03],[.08,.03,.03]])
    assert.ok(!('nodes' in t)&&!('cell' in t))
  }
  const disabled=structuredClone(caps)
  disabled.features.full_3d.enabled=false
  assert.throws(()=>Q.quickTask(r,[c],disabled,null,base),/全三维/)
  assert.throws(()=>Q.quickTask(r,[c],caps,null),/三维工作台/)
  // R2-02: partial_template directions must agree with arrangement.
  const partial={...r,port:'partial_template',Adir:'0',Ain_ctr_frac:'0.5',Ain_w_frac:'0.8',Aout_ctr_frac:'0.5',Aout_w_frac:'0.8',
    Bdir:'3',Bin_ctr_frac:'0.5',Bin_w_frac:'0.8',Bout_ctr_frac:'0.5',Bout_w_frac:'0.8'}
  assert.throws(()=>Q.quickTask({...partial,arrangement:'counter'},[c],caps,null,base),/逆流/)
  assert.throws(()=>Q.quickTask({...partial,arrangement:'cross',Bdir:'1'},[c],caps,null,base),/交叉流/)
  assert.equal(Q.quickTask({...partial,arrangement:'counter',Bdir:'1'},[c],caps,null,base).port_template.side_B.dir,1)
})
test('spline gradients are absent when off and positive when enabled',()=>{
  const field={...O.optimizationInput(defaults),kind:'continuous',method:'sobol',topology:'Gyroid',n_ctrl_x:'4',n_ctrl_y:'2',n_ctrl_z:'3',
    spline_order:'1',L_min:'3',L_max:'9',t_min:'.3',t_max:'.6',smoothness:'1'}
  const c=O.conditionInput(seed,'current')
  const build=patch=>O.optimizationTask({...field,...patch},[c],base,caps)
  assert.equal('smoothness' in build({smoothness:'0',max_grad_L:'.05'}),false)
  assert.deepEqual(build({max_grad_t:'.02'}).smoothness,{kind:'spline_gradient_v1',max_grad_t:.02})
  assert.deepEqual(build({max_grad_L:'.05',max_grad_t:'.02'}).smoothness,{kind:'spline_gradient_v1',max_grad_L:.05,max_grad_t:.02})
  for(const max_grad_L of ['','0','-1','NaN','Infinity','1e999'])assert.throws(()=>build({max_grad_L}))
  const disabled=structuredClone(caps)
  disabled.features.spline_gradient_v1.enabled=false
  assert.throws(()=>O.gradientLimits({...field,max_grad_L:'1'},disabled))
  assert.deepEqual(O.gradientLimits({...field,kind:'parametric'},caps),{})
  assert.equal(P.canResume({...view,read_only:true,can_resume:true}),false)
})
test('StudyLattice keeps only tangential port ranges and binds the locked source and geometry-only descriptor',async()=>{
  const {StudyLattice,studyGrid}=await load('study/StudyLattice.tsx')
  const {matchesMesh,meshRequest}=await load('mesh.ts')
  const {renderToStaticMarkup}=await import('react-dom/server')
  const {createElement}=await import('react')
  const {locked:study,mesh}=fixtures()
  const grid=studyGrid(study)
  assert.deepEqual(grid.domain_m,mesh.domain_m)
  for(const p of grid.ports){
    const axes=Object.keys(p.physical_opening.ranges_m)
    assert.equal(axes.length,2)
    assert.equal(axes.includes(p.face[0]),false)
  }
  const source={study,generation:31,grid}
  assert.deepEqual(meshRequest(source),{source:'study',study_token:study.study_token,pick:study.source.pick,config_sha256:study.source.config_sha256})
  assert.equal(matchesMesh(mesh,source,'S','low'),true)
  for(const patch of [{format:'tm1.surface-mesh/0'},{study_result_id:null},{geometry_only:false},{field:'Ts'},{pick},
    {phase:'B'},{config_sha256:'x'},{wall_rule:'tm1_threshold_v1'},{domain_m:[1,2,3]},{byte_length:0}])
    assert.equal(matchesMesh({...mesh,...patch},source,'S','low'),false)
  const html=renderToStaticMarkup(createElement(StudyLattice,{load:study,generation:31}))
  assert.match(html,/查看三维晶格.*仅几何预览（无热场）/s)
  assert.equal(renderToStaticMarkup(createElement(StudyLattice,{load:{...study,shape:[4,4,1]}})),'')
})

test('recovery snapshots require the same generation, original request, polling job, kind and increasing seq',()=>{
  const original=crypto.randomUUID()
  const frame=(patch={},generation=3)=>({type:'frame',generation,job,value:{...snap,kind:'ntop_build',original_request_id:original,
    actions:['cancel'],state:'running',seq:7,progress:{phase:'downloading'},...patch}})
  const initial=S.reducer({...S.initial,generation:3},frame())
  for(const event of [frame({seq:6}),frame({seq:7,settled:true}),frame({seq:8},2),
    frame({seq:8,original_request_id:job.request_id}),frame({seq:8,kind:'ntop_check'}),
    frame({seq:8,job:{...job,request_id:original}}),frame({seq:8,job:{...job,job_id:crypto.randomUUID()}})]){
    assert.equal(S.reducer(initial,event),initial)
  }
  assert.equal(P.ntopProgress(initial.snap),'正在下载结果')
  assert.ok(P.canCancel(initial.snap))
  for(const change of [{state:'settling'},{state:'publishing'},{actions:[]},{cancel_requested:true},{progress:{phase:'publishing'}}])
    assert.equal(P.canCancel({...initial.snap,...change}),false)
  const done=S.reducer(initial,frame({seq:8,state:'completed',settled:true}))
  assert.equal(P.ntopProgress(done.snap),'已完成')
  assert.equal(S.reducer(done,frame({seq:9})),done)
  for(const kind of ['ntop_check','ntop_build'])assert.equal(S.pollDelayMs(kind,true,0),40)
})

test('cold pending IDs merge with live unknown outcomes and clear on a generation change',async()=>{
  const api=await load('study/api.ts')
  const {default:contract}=await import('./fixtures/study_v1/contract.json',{with:{type:'json'}})
  for(const code of [...contract.NtopError.split('|'),'stale_generation','destination_exists','delivery_unverified']){
    const msg=api.ntopMessage(new api.StudyError({code,message_zh:'raw-engine-response'}))
    assert.match(msg,/[\u4e00-\u9fff]/)
    assert.ok(msg.includes(code)&&!msg.includes('raw-engine-response'))
  }
  assert.deepEqual(Object.keys(P.ntopPhases).sort(),contract.NtopPhase.split('|').sort())
  const current=crypto.randomUUID(),cold=crypto.randomUUID()
  const base={...S.initial,generation:3,caps:{...caps,ntop_build_v1:{...caps.ntop_build_v1,pending:true,pending_request_ids:[cold,current]}}}
  for(const code of ['submit_unknown','cancel_unknown','download_pending','save_cancelled','publish_unknown','delivery_unverified']){
    assert.ok(api.recoverable(code))
    const event={type:'recovery',generation:3,id:current,value:{code}}
    const state=S.reducer(base,event)
    assert.deepEqual(S.pendingBuildIds(state),[current,cold])
    assert.deepEqual(S.pendingBuildIds({...state,caps}),[current])
    const reset=S.reducer(state,{type:'reset',generation:4})
    assert.deepEqual(S.pendingBuildIds(S.reducer(reset,event)),[])
    assert.deepEqual(S.pendingBuildIds({...reset,caps:base.caps}),[cold,current])
  }
})
