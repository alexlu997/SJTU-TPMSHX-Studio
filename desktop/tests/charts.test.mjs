import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {setImmediate} from 'node:timers/promises'
import {createServer} from 'vite'
import {createElement} from 'react'
import {renderToStaticMarkup} from 'react-dom/server'

const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
globalThis.window=new EventTarget()
after(()=>{delete globalThis.window;return server.close()})
const load=name=>server.ssrLoadModule('/frontend/'+name)
const {checkView,computePec,evidenceIndex,evidenceKey,project,qualified,sweepChecks,sweepKey,trendKeys,usable,verificationQueue}=await load('report/protocol.ts')
const {SweepCharts,chartPosition,defaults,orderComparePoints}=await load('report/SweepCharts.tsx')
const {addStep}=await load('report/ToolTrace.tsx')
const {copiedAnswer,formatMetric}=await load('report/FactLink.tsx')
const {measureFrame,overCapacity,solveLabel,runningLabel}=await load('computeClient.ts')

const doc={id:'thread',hash:'head',seq:50}
const plan={sweep_id:'batch',sweep_hash:'selection',parameter:'a_velocity',mode:'values',
  points:Array.from({length:7},(_,index)=>({index,label:`${[0,1,0,2,3,0,4][index]||index+10} m/s`}))}
const key=sweepKey(doc,plan)
const approved={...plan,selected_indices:[1,3,4,6]}
const choice=(kind,k)=>kind==='trend'?{kind,metric:k}:{kind,pressure_side:k}
const trade=side=>choice('tradeoff',side)
const axis=unit=>({label:'坐标',unit,min:0,max:100})
const metric=(value,unit)=>({value,unit,status:'available'})
const points=[[1,10],[2,9],[2,12],[2,12]].map(([d,q],position)=>{
  const index=approved.selected_indices[position]
  return {index,position,status:'verified',sample:{
    number:position+2,job_id:'job'+position,result_id:'result'+position,row_version:1,expected_sha256:'digest'+position,
    source:{seq:10+position,fact_set_id:'set'+position,column:0},x:{kind:'numeric',value:position+1,unit:'m/s'},
    metrics:{Q:metric(q,'W/m'),dP_A:metric(d,'Pa'),dP_B:metric(d*2,'Pa'),T_out_A:metric(77,'K'),T_out_B:metric(45,'K')},
    qualification:{converged:true,physics_ok:true,applicability_ok:true,eligibility:'eligible',nu_only_applicability:false},
    changed_factors:[]
  }}
})
const sets=points.map(({sample:s},position)=>({seq:s.source.seq,id:s.source.fact_set_id,thread_id:doc.id,origin:'binding',
  runs:[{...s,...s.qualification,inlets:{A:{u_mps:position+1,P_in_Pa:12,T_in_K:340,control:'velocity',mass_flow_kg_s:null,type:'air'},
    B:{u_mps:4,P_in_Pa:12,T_in_K:300,control:'velocity',mass_flow_kg_s:null,type:'water'}},dimension:2,result_sha256:s.expected_sha256}]}))
const plots=[...trendKeys.map(k=>choice('trend',k)),trade('A'),trade('B')].map(c=>{
  const x=c.kind==='tradeoff'?'dP_'+c.pressure_side:null,y=c.metric??'Q'
  return {choice:c,available:true,axes:{x:axis(x?'Pa':'m/s'),y:axis(points[0].sample.metrics[y].unit)},
    ticks:{x:[{label:'0',value:0}],y:[]},segments:x?[]:[[3,4]],notes:[],
    marks:points.map(({index,sample:s})=>({index,x:x?s.metrics[x].value:s.x.value,y:s.metrics[y].value,eligible:true})),
    nondominated_indices:x?[1,4,6]:[]}
})
const view={format:'SweepView/v1',key,view_digest:'v',generation:3,parameter:'a_velocity',mode:'values',axis_kind:'numeric',points,plots}
const check=v=>checkView(v,key,3,plan,approved,sets)
function render(v,pref){
  return renderToStaticMarkup(createElement(SweepCharts,{view:check(v),flow:{},sources:sets,preferences:new Map([['batch',pref]])}))
}

test('render the seven ordered host plots, preserve sparse indices, units and tied non-dominated samples',()=>{
  for(const c of plots.map(p=>p.choice)){
    const html=render(view,{mode:c.kind,side:c.pressure_side,metric:c.metric})
    assert.match(html,/viewBox="0 0 1600 900"/)
    assert.equal(html.match(/data-chart-index=/g).length,4)
    assert.equal(html.match(/data-sweep-row=/g).length,4)
    assert.equal(html.match(/data-frontier="true"/g)?.length??0,c.kind==='tradeoff'?3:0)
    assert.ok(html.includes('data-chart-index="3" data-frontier="false"'))
    assert.equal(html.match(/class="trend-line"/g)?.length??0,c.kind==='tradeoff'?0:1)
    assert.ok(!html.includes('job0')&&!html.includes('result0')&&!html.includes('data-sweep-summarize'))
    assert.ok(html.includes('W/m')&&html.includes('data-save-chart="png"'))
  }
  assert.equal(chartPosition(axis('Pa'),0,false),220)
  assert.equal(chartPosition(axis('K'),100,true),172)
  assert.equal(chartPosition(axis('K'),50,true),417)
  assert.deepEqual(defaults(view,new Map([['batch',{metric:'T_out_B',side:'B'}]])),[plots[4],plots[6]])
})

test('reject stale, crossed, unverified or misleading descriptors and do not invent missing points',()=>{
  for(const change of [v=>v.key.hash='other',v=>v.key.through_seq--,v=>v.generation++,v=>v.points[0].position++,
    v=>v.points[1].index=1,v=>v.points[2].sample.job_id='job0',v=>v.points[2].sample.source.column=1,
    v=>v.points[0].status='unavailable',v=>v.points[0].sample.qualification.eligibility='rejected',v=>v.points[0].sample.metrics.Q.unit='W',v=>v.plots[2].marks[3].x=NaN,
    v=>{v.points[1].sample.x.value=99;for(const p of v.plots.slice(0,5))p.marks[1].x=99},
    v=>v.plots[3].segments=[[1,6]],v=>v.plots[1].marks[0].y=15,v=>v.plots[0].ticks.x[0].value=Infinity,
    v=>v.plots[6].nondominated_indices.push(7),v=>v.plots.reverse()]){
    const v=structuredClone(view)
    change(v)
    assert.throws(()=>check(v),/冲突/)
  }
  // Revoke stale authorization when a sweep point becomes unavailable or conflicts (P1-4).
  const owner=new Map(sets.map(s=>[s.seq,'batch']))
  const initial=sweepChecks('batch',sets,owner,view)
  assert.equal(initial[evidenceKey(sets[1])],true)
  const gap=structuredClone(view)
  gap.points[1]={index:3,position:1,status:'unavailable'}
  for(const plot of gap.plots){plot.marks.splice(1,1);plot.segments=[]}
  const afterGap={...initial,...sweepChecks('batch',sets,owner,gap)}
  assert.equal(afterGap[evidenceKey(sets[1])],false)
  assert.equal(afterGap[evidenceKey(sets[0])],true)
  const block={kind:'assistant',seq:42,text:'hidden',segments:[{reference:{...points[1].sample.source,metric:'Q'}}]}
  assert.match(copiedAnswer({block,sets,checked:afterGap}),/引用未核验/)
  assert.doesNotMatch(copiedAnswer({block,sets,checked:afterGap}),/9\.00/)
  const afterConflict={...initial,...sweepChecks('batch',sets,owner)}
  assert.ok(sets.every(s=>afterConflict[evidenceKey(s)]===false))
  // Saved manual thread limit above current host capacity stays readable as overCapacity (P1-5).
  assert.equal(overCapacity({revision:1,choice:{mode:'manual',threads:16},max_threads:8,auto_threads:8,cpu_limit:16,policy_version:1}),true)
  assert.equal(overCapacity({revision:1,choice:{mode:'auto'},max_threads:8,auto_threads:8,cpu_limit:8,policy_version:1}),false)
  const html=render(gap)
  assert.match(html,/历史快照，原件未复核/)
  assert.equal(html.match(/data-chart-index=/g).length,3)
  assert.equal(html.match(/data-sweep-row=/g).length,4)
  assert.doesNotMatch(html,/class="trend-line"/)
  for(const prop of ['converged','physics_ok','applicability_ok','eligibility','nu_only_applicability']){
    const sample=structuredClone(points[0].sample)
    sample.qualification[prop]=prop==='nu_only_applicability'
    assert.equal(qualified(sample),false)
  }
  assert.equal(usable('Q',metric(null,'W')),false)
  assert.equal(usable('dP_A',metric(5,'kPa')),false)
})

test('a prefix cannot import future approvals or unrelated comparison evidence',()=>{
  const events=[['sweep',{...plan,phase:'proposed'}],['sweep',{...approved,phase:'approved',point_requests:['a','b','c','d']}],
    ['binding',{request_id:'c',job_id:'job2'}],['evidence',sets[2]],['evidence',{...sets[2],seq:14,origin:'compare_runs'}]]
    .map(([kind,value],i)=>({seq:i+1,kind,payload:JSON.stringify(value)}))
  assert.equal(evidenceIndex(project(events.slice(0,1))).sweeps.size,0)
  const index=evidenceIndex(project(events))
  assert.deepEqual([...index.owner],[[12,'batch']])
  assert.equal(sweepKey(doc,plan,3).through_seq,3)
})
test('a 50-source queue coalesces requests, prioritizes visible items, and closes before the next source',async()=>{
  const visited=[]
  let active=0,peak=0
  const queue=verificationQueue(async k=>{
    peak=Math.max(++active,peak);visited.push(k)
    await Promise.resolve();active--
  })
  for(let n=1;n<=50;n++){queue.add(n);queue.add(n)}
  queue.add(47,true);queue.add(47,true)
  await setImmediate()
  assert.equal(peak,1)
  assert.equal(visited.length,50)
  assert.deepEqual(visited.slice(0,2),[1,47])
  assert.equal(new Set(visited).size,50)
  queue.add(51);queue.add(52);queue.close()
  await setImmediate()
  assert.equal(visited.at(-1),51)
})
test('tool events are scoped and omit raw input, repeated terminals and unknown tools',()=>{
  const trace={id:'r',thread:'t',generation:3,steps:[],seq:0}
  const p={format:'ToolStep/v1',generation:3,thread_id:'t',request_id:'r',step:1,round:1,seq:1,tool:'propose_sweep',
    phase:'start',summary:{point_count:3,secret:'forbidden',preset:'forbidden'},elapsed_ms:0,reason_code:null}
  for(const ch of [{generation:4},{thread_id:'old'},{request_id:'old'},{round:7},{seq:0},{tool:'unknown'},{phase:'ok'}])
    assert.equal(addStep(trace,{...p,...ch}),trace)
  const start=addStep(trace,p)
  assert.doesNotMatch(JSON.stringify(start),/forbidden/)
  assert.equal(addStep(start,p),start)
  const end={...p,seq:2,phase:'awaiting_approval',elapsed_ms:57}
  const done=addStep(start,end)
  assert.equal(done.steps[0].elapsed,57)
  assert.equal(addStep(done,{...end,seq:3}),done)
})
test('copy formats only verified preceding references and host scrubbed text',()=>{
  const s=points[0].sample
  const block={kind:'assistant',seq:42,text:'hidden',segments:[{text:'比较 '},{reference:{...s.source,metric:'Q'}}]}
  assert.match(copiedAnswer({block,sets,checked:{[evidenceKey(sets[0])]:true}}),/#2 换热量 10.00 W\/m/)
  const other={...sets[0],seq:22}
  assert.match(copiedAnswer({block,sets,checked:{[evidenceKey(other)]:true}}),/引用未核验/)
  for(const [seq,checked] of [[42,{}],[9,{[evidenceKey(sets[0])]:true}]]){
    const text=copiedAnswer({block:{...block,seq},sets,checked})
    assert.match(text,/引用未核验/)
    assert.doesNotMatch(text,/hidden|set0|job0|W\/m/)
  }
})
test('only matched visible Ts frames have an upper bound from the last status call',()=>{
  const runtime={job_id:'job',result_id:'result',stage:'completed',cpu_limit:8,attempt_no:1,solve_ms:11854,ready_age_ms:40,postprocess_ms:12}
  const job={id:'job',state:'completed',runtime}
  assert.equal(solveLabel(job,'result'),'求解 11.9 s')
  assert.equal(solveLabel(job,'other'),undefined)
  assert.equal(runningLabel({...job,runtime:{...runtime,stage:'writing'}}),'写入结果 · 线程上限 8')
  const done={generation:2,runtime,start:0,request:12000,received:12058}
  const frame={generation:2,job_id:'job',result_id:'result',view_epoch:1,field:'Ts',mode:0,visible:true,submitted_ms:12100,raf_ms:12160}
  assert.deepEqual(measureFrame(done,frame,12170),{upper:200,lower:102,afterSolve:212,complete:12058,frame:12160,epoch:1})
  for(const detail of [{generation:3},{job_id:'other'},{result_id:'other'},{field:'Ta'},{mode:1},{visible:false},{raf_ms:10}])
    assert.equal(measureFrame(done,{...frame,...detail},12170),undefined)
  assert.equal(measureFrame({...done,runtime:{...runtime,ready_age_ms:undefined}},frame,12170),undefined)
})

test('settings uses a single unmodified Ctrl+, stroke outside dialogs and IME',async()=>{
  const {actionFor}=await server.ssrLoadModule('/frontend/hotkeys.ts')
  const stroke={ctrlKey:true,key:','}
  assert.equal(actionFor(stroke,false),'settings')
  assert.equal(actionFor(stroke,true),undefined)
  for(const extra of [{ctrlKey:false},{isComposing:true},{keyCode:229},{repeat:true},
    {altKey:true},{metaKey:true},{shiftKey:true}])assert.equal(actionFor({...stroke,...extra},false),undefined)
  assert.equal(actionFor({...stroke,key:'s'},false),'save')
  assert.equal(actionFor({...stroke,key:'Enter'},false),'run')
})

test('H30 metrics format cleanly without percent signs and compute baseline-relative PEC',()=>{
  assert.equal(formatMetric({value:0.0125,unit:'1',status:'available'},'energy_imbalance_rel'),'1.25 %')
  assert.equal(formatMetric({value:0.7041,unit:'1',status:'available'},'effectiveness'),'0.7041')
  assert.equal(formatMetric({value:24.926,unit:'1',status:'available'},'Nu_A'),'24.93')
  assert.equal(formatMetric({value:6335.25,unit:'1',status:'available'},'Re_A'),'6,335.3')
  assert.equal(formatMetric({value:1.7312,unit:'1',status:'available'},'f_D_A'),'1.731')
  assert.equal(formatMetric({value:0.4328,unit:'1',status:'available'},'f_F_A'),'0.4328')
  assert.match(formatMetric({value:443.43,unit:'W/(m2 K)',status:'available'},'h_A_A'),/443\.43 W\/\(m²·K\)/)
  assert.match(formatMetric({value:310085,unit:'W/(m3 K)',status:'available'},'h_v_A'),/3\.101e\+5 W\/\(m³·K\)/)
  const base={Nu_A:metric(20,'1'),f_D_A:metric(1,'1'),Nu_B:metric(30,'1'),f_D_B:metric(2,'1')}
  const cand={Nu_A:metric(40,'1'),f_D_A:metric(8,'1'),Nu_B:metric(45,'1'),f_D_B:metric(2,'1')}
  assert.equal(computePec(base,base,'A',true).value,1)
  assert.ok(Math.abs(computePec(base,cand,'A',false).value-1)<1e-12)
  assert.ok(Math.abs(computePec(base,cand,'B',false).value-1.5)<1e-12)
  assert.equal(computePec(base,{Nu_A:metric(40,'1'),f_D_A:metric(0,'1')},'A',false).status,'unavailable')
  assert.equal(overCapacity({revision:1,choice:{mode:'manual',threads:64},max_threads:48,auto_threads:48,cpu_limit:64,policy_version:1}),true)
  assert.equal(overCapacity({revision:1,choice:{mode:'manual',threads:48},max_threads:64,auto_threads:64,cpu_limit:48,policy_version:1}),false)
  const vH30=structuredClone(view)
  const sH30=structuredClone(sets)
  for(let i=0;i<vH30.points.length;i++){
    const em={LMTD:metric(20+i,'K'),UA:metric(50+5*i,'W/K'),U:metric(150+10*i,'W/(m2 K)'),effectiveness:metric(0.6+0.05*i,'1'),NTU:metric(1.5+0.2*i,'1'),
      h_v_A:metric(30000,'W/(m3 K)'),h_v_B:metric(40000,'W/(m3 K)'),h_A_A:metric(400,'W/(m2 K)'),h_A_B:metric(500,'W/(m2 K)'),
      Nu_A:metric(20+5*i,'1'),Nu_B:metric(25,'1'),Re_A:metric(600+100*i,'1'),Re_B:metric(300,'1'),
      f_D_A:metric(1.5+0.2*i,'1'),f_D_B:metric(2.0,'1'),f_F_A:metric((1.5+0.2*i)/4,'1'),f_F_B:metric(0.5,'1')}
    vH30.points[i].sample.engineering_metrics=em
    Object.assign(sH30[i].runs[0].metrics,em)
    sH30[i].runs[0].ports={A:{dir:0},B:{dir:3}}
  }
  const checked=checkView(vH30,key,3,plan,approved,sH30)
  const html=renderToStaticMarkup(createElement(SweepCharts,{view:checked,flow:{},sources:sH30,preferences:new Map([['batch',{mode:'trend',metric:'Q',side:'A'}]])}))
  assert.match(html,/工程性能指标（H30）与相对基准 PEC/)
  assert.match(html,/data-pec-baseline/)
  assert.equal(html.match(/data-pec-sweep-row=/g).length,4)
  // P2-F02: focusable fact targets exist for all H30 metrics including Nu_A, UA, h_v_A, h_A_A.
  assert.match(html,/id="fact-10-0-Nu_A"/)
  assert.match(html,/id="fact-10-0-UA"/)
  assert.match(html,/id="fact-10-0-h_v_A"/)
  assert.match(html,/id="fact-10-0-h_A_A"/)
  // P2-N02: cross-flow basis note appears for dir 0/3 runs, including single verified point without PEC table.
  assert.match(html,/叉流按逆流端差计算，未作叉流修正/)
  const singleView=structuredClone(checked)
  singleView.points=singleView.points.map((p,idx)=>idx===0?p:{index:p.index,position:p.position,status:'pending'})
  const singleHtml=renderToStaticMarkup(createElement(SweepCharts,{view:singleView,flow:{},sources:sH30,preferences:new Map([['batch',{mode:'trend',metric:'Q',side:'A'}]])}))
  assert.doesNotMatch(singleHtml,/data-pec-baseline/)
  assert.match(singleHtml,/id="fact-10-0-UA"/)
  assert.match(singleHtml,/叉流按逆流端差计算，未作叉流修正/)
  // P2-F03: selected PEC baseline is placed first when included in compare selection.
  const pts=checked.points.filter(p=>p.status==='verified')
  assert.deepEqual(orderComparePoints(pts,[pts[0].index,pts[2].index],pts[2]).map(p=>p.index),[pts[2].index,pts[0].index])
  assert.deepEqual(orderComparePoints(pts,[pts[0].index,pts[1].index],pts[2]).map(p=>p.index),[pts[0].index,pts[1].index])
  // P2-F01: tampered, omitted, emptied, or extra engineering_metrics must trigger conflict in checkView.
  const badVal=structuredClone(vH30)
  badVal.points[0].sample.engineering_metrics.Nu_A.value=999
  assert.throws(()=>checkView(badVal,key,3,plan,approved,sH30),/冲突/)
  const missingKey=structuredClone(vH30)
  delete missingKey.points[0].sample.engineering_metrics.Nu_A
  assert.throws(()=>checkView(missingKey,key,3,plan,approved,sH30),/冲突/)
  const emptyObj=structuredClone(vH30)
  emptyObj.points[0].sample.engineering_metrics={}
  assert.throws(()=>checkView(emptyObj,key,3,plan,approved,sH30),/冲突/)
  const omittedObj=structuredClone(vH30)
  delete omittedObj.points[0].sample.engineering_metrics
  assert.throws(()=>checkView(omittedObj,key,3,plan,approved,sH30),/冲突/)
  const extraPec=structuredClone(vH30)
  extraPec.points[0].sample.engineering_metrics.PEC_A=metric(1.1,'1')
  assert.throws(()=>checkView(extraPec,key,3,plan,approved,sH30),/冲突/)
})
