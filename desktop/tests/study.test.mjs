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
  // Initial startup refreshes once; model switch or history open (externalBusy flips while hidden) adds 0 calls.
  assert.deepEqual(S.decideCapsRefresh({gen:0,visible:false,externalBusy:false},{gen:4,visible:false,externalBusy:false}),{refresh:true,recover:true})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:false},{gen:4,visible:false,externalBusy:true},'idle'),{refresh:false,recover:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:true},{gen:4,visible:false,externalBusy:false},'idle'),{refresh:false,recover:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:true,externalBusy:false},{gen:4,visible:false,externalBusy:false},'idle'),{refresh:false,recover:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:false},{gen:4,visible:true,externalBusy:false},'idle'),{refresh:true,recover:true})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:true,externalBusy:true},{gen:4,visible:true,externalBusy:false},'idle'),{refresh:false,recover:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:true,externalBusy:true},{gen:4,visible:true,externalBusy:false},'run'),{refresh:true,recover:false})
  assert.deepEqual(S.decideCapsRefresh({gen:4,visible:false,externalBusy:false},{gen:5,visible:false,externalBusy:false},'idle'),{refresh:true,recover:true})

  // Coalescer merges concurrent same-generation caps calls and upgrades recover flag.
  const coalescer=S.createCapsCoalescer()
  let rpcCount=0,release,recovered=false
  const p1=coalescer.run(4,false,false,async(_,shouldRecover)=>{
    rpcCount++
    await new Promise(r=>{release=r})
    recovered=shouldRecover()
    return 'ok'
  })
  const p2=coalescer.run(4,true,false,async()=>{rpcCount++;return 'dup'})
  assert.equal(p1,p2)
  assert.equal(rpcCount,1)
  release()
  assert.equal(await p1,'ok')
  assert.equal(recovered,true)

  // Adaptive poll delay tightens fast ephemeral preview/seed/load polls and keeps backoff fallback.
  assert.deepEqual([0,1,2,3,4].map(n=>S.pollDelayMs('preview',true,n)),[40,80,150,300,300])
  assert.equal(S.pollDelayMs('parametric',true,0),350)
  assert.equal(S.pollDelayMs('parametric',false,0),1000)

  // Normalized BO acquisition display labels.
  assert.deepEqual([P.methods.qlognehvi,P.methods.qlognei,P.methods.sobol],['qLogNEHVI','qLogNEI','Sobol 采样'])

  // Progressive pagination preserves selection on continuation pages and clears it on a fresh open.
  const first=S.reducer({...S.initial,generation:9},{type:'view',generation:9,tab:'optimization',view,loadingRows:true,continuation:false})
  assert.equal(first.optimization.loadingRows,true)
  const withSelection=S.reducer(first,{type:'patch',generation:9,value:{optimization:{...first.optimization,selected:rows[0].key}}})
  const done=S.reducer(withSelection,{type:'view',generation:9,tab:'optimization',view,loadingRows:false,continuation:true})
  assert.equal(done.optimization.loadingRows,false)
  assert.equal(done.optimization.selected,rows[0].key)
  const reopened=S.reducer(done,{type:'view',generation:9,tab:'optimization',view,loadingRows:false,continuation:false})
  assert.equal(reopened.optimization.selected,undefined)
})
