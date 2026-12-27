import assert from 'node:assert/strict'
import {test} from 'node:test'
import {createElement as el} from 'react'
import {renderToStaticMarkup as render} from 'react-dom/server'
import {load,connect} from './fixtures/study_v1/server.mjs'
import {fixtures} from './fixtures/study_v1/mock.mjs'

const {calibrationLabel,LEGACY_CO2_NOTE,reasons}=await load('calibration.ts')
const {CalibrationBadge}=await load('CalibrationBadge.tsx')
const {Compare}=await load('report/Compare.tsx')
const {FactCalibration,factPhysics}=await load('report/FactLink.tsx')
const {copyHistory,parameters,archive}=await load('workbench/history.ts')
const {MigrationNotice}=await load('workbench/ArchiveParameters.tsx')
const {solved,prepared}=fixtures()
const label=e=>calibrationLabel({calibration_evidence:e})
const badge=(e,props={})=>render(el(CalibrationBadge,{calibration_evidence:e,...props}))

test('measured is never forged without an approved index and arbitrary physics labels or notes never leak',()=>{
  assert.equal(label(solved),'实验标定外推（实测组合未核实）')
  const e=structuredClone(solved)
  e.overall.status='measured'
  assert.equal(label(e),'实验口径未核实')
  e.overall.reasons=[]
  for(const fake of ['','   ','NO-SUCH-CAMPAIGN','record']){
    for(const side of Object.values(e.sides))Object.assign(side,{measured_match:true,campaign_record_id:fake,reasons:[]})
    assert.equal(label(e),'实验口径未核实')
    for(const bad of ['原实测标定内','实验标定 · 实测内']){
      const html=badge(e,{physics_label:bad,physics_note:bad})
      assert.equal(html.includes('原实测标定内'),false)
      assert.equal(html.includes('实测内'),false)
    }
  }
  for(const bad of ['原实测标定内','实验标定 · 实测内']){
    for(const html of [
      badge(solved,{physics_label:bad,physics_note:bad}),
      badge(null,{read_only:true,physics_label:bad,physics_note:bad}),
      render(el(FactCalibration,{run:{number:1,job_id:'j',dimension:2,topology:'Gyroid',actual_shape:[2,2],
        inlets:{A:{type:'air'},B:{type:'water'}},metrics:{},eligibility:'rejected',converged:true,
        calibration_evidence:solved,physics_label:bad,physics_note:bad}})),
      render(el(FactCalibration,{run:{number:1,job_id:'j',dimension:2,topology:'Gyroid',actual_shape:[2,2],
        inlets:{A:{type:'air'},B:{type:'water'}},metrics:{},eligibility:'rejected',converged:true,
        read_only:true,calibration_evidence:null,physics_label:bad,physics_note:bad}})),
    ]){
      assert.equal(html.includes('原实测标定内'),false,html)
      assert.equal(html.includes('实测内'),false,html)
    }
  }
  assert.equal(calibrationLabel({calibration_evidence:null,read_only:true,physics_label:'原实测标定内'}),'历史只读归档（口径未核实）')
  assert.ok(badge(null,{read_only:true,physics_label:'历史原口径 · cfd_smooth',physics_note:LEGACY_CO2_NOTE}).includes(LEGACY_CO2_NOTE))
  assert.equal(label({...e,overall:{...e.overall,status:'unverified'}}),'实验口径未核实')
  assert.equal(label(null),'实验口径未核实')
})
test('stage, parameter windows, solver and two qualifications remain independent',()=>{
  assert.match(badge(prepared),/预检预测/)
  assert.doesNotMatch(badge(prepared,{converged:true}),/已收敛/)
  const e=structuredClone(solved)
  assert.match(badge({...e,stage:'screening'},{converged:true}),/筛选阶段未实算/)
  e.overall.reasons.push({code:'unmapped',side:'B',target:'thermal'})
  const html=badge(e,{converged:true,formal_eligible:false,exploration_eligible:true})
  for(const expected of ['求解终态','标定窗','运行窗','已收敛','探索评分资格 · 通过','正式设计资格 · 未通过',
    'B · thermal · unmapped',e.resources_sha256,e.overall.evidence_sha256])assert.ok(html.includes(expected),expected)
  for(const key of 'velocity geometry specimen_clamp size asymmetry continuous_field fluid_transfer fluid_pair side_role port topology_transfer dimension grid solver_settings measurement_unverified nu_re nu_pr'.split(' '))
    assert.match(reasons[key],/\p{Script=Han}/u)
})
test('old CO2 shows only the fixed corrections verified in its original, read-only record',()=>{
  const old={read_only:true,physics_label:'历史原口径 · cfd_smooth',legacy_co2:{verified:true,sides:['B'],scale_K:1.1234}}
  assert.match(badge(null,old),/历史原口径 · cfd_smooth · 只读.*K 倍率 1.1234/s)
  old.legacy_co2.verified=false
  assert.doesNotMatch(badge(null,old),/固定修正/)
  assert.equal(calibrationLabel(factPhysics({read_only:false,calibration_evidence:null})),'实验口径未核实')
  // R3-03: legacy report_facts payloads (with or without explicit read_only/null calibration_evidence) preserve cfd_smooth + CO2 note.
  const baseRun={number:1,job_id:'j',dimension:2,topology:'Gyroid',actual_shape:[2,2],
    metrics:{},eligibility:'rejected',converged:true}
  for(const run of [
    {...baseRun,inlets:{A:{type:'air'},B:{type:'water'}},physics_label:'历史原口径 · cfd_smooth'},
    {...baseRun,inlets:{A:{type:'air'},B:{type:'water'}},read_only:true,calibration_evidence:null,physics_label:'历史原口径 · cfd_smooth'},
    {...baseRun,inlets:{A:{type:'air'},B:{type:'water'}}},
  ]){
    const html=render(el(FactCalibration,{run}))
    assert.ok(html.includes('历史原口径 · cfd_smooth · 只读'),html)
    assert.equal(html.includes('实验口径未核实'),false,html)
    assert.equal(html.includes(LEGACY_CO2_NOTE),false,html)
  }
  for(const run of [
    {...baseRun,inlets:{A:{type:'co2'},B:{type:'water'}},physics_label:'历史原口径 · cfd_smooth',physics_note:LEGACY_CO2_NOTE},
    {...baseRun,inlets:{A:{type:'co2'},B:{type:'water'}},read_only:true,calibration_evidence:null,physics_label:'历史原口径 · cfd_smooth',physics_note:LEGACY_CO2_NOTE},
    {...baseRun,inlets:{A:{type:'co2'},B:{type:'water'}}},
  ]){
    const html=render(el(FactCalibration,{run}))
    assert.ok(html.includes('历史原口径 · cfd_smooth · 只读'),html)
    assert.ok(html.includes(LEGACY_CO2_NOTE),html)
  }
})
test('history reload is read-only and copy validates the original job before applying migration',async()=>{
  const row={job_id:'original',row_version:8,root_job_id:'original',number:7,read_only:true}
  const origin={kind:'history',number:7,job_id:row.job_id,label:'旧算例',config_sha256:'1'.repeat(64)}
  const calls=[]
  await connect((name,args)=>{
    calls.push([name,args])
    return {...row,item:row,source:origin,config:{df_mode:name==='history_copy'?'experimental':'cfd_smooth'},
      calibration_evidence:null,migration:'复制后改用实验标定外推',changes:[{field:'df_mode',before:'cfd_smooth',after:'experimental'}]}
  })
  const run=await archive(row)
  assert.equal(run.entry.read_only,true)
  assert.equal(run.job.calibration_evidence,null)
  assert.equal((await parameters(row)).config.df_mode,'cfd_smooth')
  const copy=await copyHistory(row)
  assert.equal(copy.config.df_mode,'experimental')
  assert.match(render(el(MigrationNotice,copy)),/复制后改用实验标定外推.*df_mode.*cfd_smooth.*experimental/s)
  assert.deepEqual(calls.map(([name])=>name),['history_open','history_parameters','history_copy'])
  for(const [,args] of calls)assert.deepEqual(args,{jobId:'original',rowVersion:8,generation:31})
  origin.job_id='replacement'
  await assert.rejects(copyHistory(row),/历史来源已变更/)
})
test('grouped comparison follows group columns and preserves sealed FactSet identity without PEC or a baseline',()=>{
  const runs=[0,1,2].map(i=>({number:i+1,job_id:'job'+i,dimension:3,topology:'Gyroid',actual_shape:[3,4,5],
    inlets:{A:{type:'co2'},B:{type:'sco2'}},metrics:{Q:{value:5+i,unit:'W',status:'available'},Nu_A:{value:12,unit:'1',status:'available'}},
    eligibility:'rejected',nu_only_applicability:false,...(i!==1?{calibration_evidence:solved,read_only:false}:{})}))
  const set={id:'sealed',seq:9,runs,comparison:{format:'Comparison/v1',baseline:null,grouped_only:true,
    groups:[{policy_id:'desktop_hx_v1',columns:[0,2]},{policy_id:'legacy',columns:[1]}],
    columns:runs.map((r,i)=>({physics_label:i===1?'历史原口径':'当前实验口径',changed_factors:i?['口径变化']:[]})),rows:[]}}
  const before=structuredClone(set)
  const html=render(el(Compare,{set,narrow:true,checked:true}))
  assert.match(html,/口径不同，仅分组并列.*口径变化/s)
  assert.match(html,/data-inspect="0".*data-inspect="2".*data-inspect="1"/s)
  assert.doesNotMatch(html,/data-delta|data-relative|data-pec|设为基准/)
  assert.match(html,/历史原口径 · cfd_smooth/)
  assert.deepEqual(set,before)
})
