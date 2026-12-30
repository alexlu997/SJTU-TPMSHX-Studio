import {LEGACY_CO2_NOTE,calibrationLabel,type Physics} from '../calibration'
import {CalibrationBadge} from '../CalibrationBadge'
import {useState} from 'react'
import {ArrowUpRight,Copy} from 'lucide-react'
import {heat,pressure,type Metric} from '../data'
import {evidenceKey,resolveFact,type Block,type FactRef,type FactSet,type EvidenceSet,type Facts} from './protocol'

// Keep the sealed run intact. Only the view adds labels to legacy facts.
type FactPhysicsInput=Facts&{inlets?:Partial<Record<'A'|'B',{type?:string}>>}
export function factPhysics(run:FactPhysicsInput):Physics{
  if(run.calibration_evidence)return run
  if(run.read_only===false)return {read_only:false,calibration_evidence:null}
  const hasCo2=run.inlets?.A?.type==='co2'||run.inlets?.B?.type==='co2'
  const note=run.physics_note===LEGACY_CO2_NOTE||(run.physics_note===undefined&&hasCo2)?LEGACY_CO2_NOTE:undefined
  if(run.physics_label===undefined||run.physics_label==='历史原口径 · cfd_smooth')
    return {read_only:true,calibration_evidence:null,physics_label:'历史原口径 · cfd_smooth',physics_note:note}
  return {read_only:true,calibration_evidence:null,physics_label:run.physics_label}
}
export function FactCalibration({run}:{run:FactPhysicsInput}){
  return <CalibrationBadge {...factPhysics(run)} converged={run.converged}
    formal_eligible={run.eligibility==='unverified'?null:run.eligibility==='eligible'}/>
}

export type Inspect=(set:FactSet,column:number,metric?:string)=>void
export const metricName:Record<string,string>={Q:'换热量',dP_A:'A 侧压降',dP_B:'B 侧压降',T_out_A:'A 侧出口温度',T_out_B:'B 侧出口温度',
  energy_imbalance_rel:'能量不平衡率',u_A:'A 入口速度',u_B:'B 入口速度',T_in_A:'A 入口温度',T_in_B:'B 入口温度',P_in_A:'A 入口压力',P_in_B:'B 入口压力'}
export const h30MetricKeys=[
  'LMTD','UA','U','effectiveness','NTU',
  'h_v_A','h_v_B','h_A_A','h_A_B',
  'Nu_A','Nu_B','Re_A','Re_B','f_D_A','f_D_B','f_F_A','f_F_B',
] as const
export type H30MetricKey=typeof h30MetricKeys[number]
export const h30MetricName:Record<string,string>={
  LMTD:'对数平均温差 LMTD',UA:'总热导 UA',U:'总传热系数 U',effectiveness:'传热有效度 ε',NTU:'传热单元数 NTU',
  h_v_A:'A 侧体积换热系数 hv',h_v_B:'B 侧体积换热系数 hv',
  h_A_A:'A 侧面积换热系数 hA',h_A_B:'B 侧面积换热系数 hA',
  Nu_A:'A 侧努塞尔数 Nu',Nu_B:'B 侧努塞尔数 Nu',
  Re_A:'A 侧雷诺数 Re',Re_B:'B 侧雷诺数 Re',
  f_D_A:'A 侧达西摩擦因子 fD',f_D_B:'B 侧达西摩擦因子 fD',
  f_F_A:'A 侧范宁摩擦因子 fF',f_F_B:'B 侧范宁摩擦因子 fF',
  PEC_A:'A 侧综合换热因子 PEC',PEC_B:'B 侧综合换热因子 PEC',
}
export const allMetricName:Record<string,string>={...metricName,...h30MetricName}
export function isH30Metric(key:string):boolean{
  return Object.hasOwn(h30MetricName,key)
}
export function formatMetric(m:Metric|undefined,key?:string){
  if(!m||m.value===null||m.status!=='available')return '未核实'
  const v=m.value
  if(m.unit==='Pa')return pressure(v)
  if(m.unit==='1'){
    if(!key||key==='energy_imbalance_rel')return Number((v*100).toPrecision(5))+' %'
    if(key.startsWith('Re_'))return Math.abs(v)>=100?v.toLocaleString('en-US',{maximumFractionDigits:1}):String(Number(v.toPrecision(4)))
    if(key.startsWith('f_'))return v!==0&&Math.abs(v)<1e-3?v.toExponential(3):String(Number(v.toPrecision(4)))
    return String(Number(v.toPrecision(4)))
  }
  if(m.unit==='W/(m3 K)')return (Math.abs(v)>=1e5?v.toExponential(3):heat(v))+' W/(m³·K)'
  if(m.unit==='W/(m2 K)')return heat(v)+' W/(m²·K)'
  return (m.unit.startsWith('W')?heat(v):Number(v.toPrecision(6)))+' '+m.unit
}
export function FactLink({link,set,locate,inspect}:{link:FactRef;set?:EvidenceSet;locate:(ref:FactRef)=>void;inspect?:Inspect}){
  const m=set&&resolveFact(set,link)
  if(!m||!set)return <>引用未核验</>
  if(set.format==='StudyFactSet/v1'||set.format==='QcFactSet/v1')return <span className="fact-link">
    <button title={'定位记录 '+set.seq+' · '+link.metric} data-fact={link.metric} onClick={()=>locate(link)}>{formatMetric(m,link.metric)}</button>
  </span>
  const related=!['Q','energy_imbalance_rel','LMTD','UA','U','effectiveness','NTU'].includes(link.metric)
  const name='#'+set.runs[link.column].number+' '+(allMetricName[link.metric]??link.metric)
  return <span className="fact-link">
    <button title={name+' · '+m.value+' '+m.unit+' · '+calibrationLabel(factPhysics(set.runs[link.column]))} data-fact={link.metric} onClick={()=>locate(link)}>{formatMetric(m,link.metric)}</button>
    {related&&<button aria-label={'在工作台查看'+name+'的相关场'} title="查看相关场，场值不等于汇总指标" disabled={!inspect}
      onClick={()=>inspect?.(set,link.column,link.metric)}><ArrowUpRight size={14}/></button>}
  </span>
}

type AnswerProps={block:Extract<Block,{text:string}>;sets:EvidenceSet[];checked:Record<string,boolean>}
export function copiedAnswer({block,sets,checked}:AnswerProps){
  const text=block.segments?.map(part=>{
    if('text' in part)return part.text
    const ref=part.reference
    const set=sets.find(s=>s.seq===ref.seq&&s.seq<block.seq&&checked[evidenceKey(s)])
    const m=set&&resolveFact(set,ref)
    if(set&&m&&!('runs' in set))return '记录 '+set.seq+' · '+ref.metric+' '+formatMetric(m,ref.metric)
    return set&&m&&'runs' in set?'#'+set.runs[ref.column].number+' '+(allMetricName[ref.metric]??ref.metric)+' '+formatMetric(m,ref.metric):'引用未核验'
  }).join('')??block.text
  return 'AI 解读 · 文字未核验\n'+text.replace(/\[\[fact[^]*?(?:\]\]|$)/gi,'引用未核验')
    .replace(/\b(?:[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}|[\da-f]{64}|sk-[\w-]{8,})\b/gi,'〔已隐藏〕')
}
export function CopyAnswer(props:AnswerProps){
  const [notice,notify]=useState('')
  async function copy(){
    try{
      await navigator.clipboard.writeText(copiedAnswer(props))
      notify('已复制')
    }catch{notify('剪贴板不可用，请选择回答文字后按 Ctrl+C。')}
  }
  return <div className="answer-actions"><button aria-label="复制回答" title="复制回答" onClick={copy}><Copy size={14}/>复制</button>
    <span role="status">{notice}</span></div>
}
