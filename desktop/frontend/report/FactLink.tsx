import {useState} from 'react'
import {ArrowUpRight,Copy} from 'lucide-react'
import type {Metric} from '../data'
import {heat,pressure} from '../data'
import {evidenceKey,resolveFact,type Block,type FactRef,type FactSet} from './protocol'

export type Inspect=(set:FactSet,column:number,metric?:string)=>void
export const metricName:Record<string,string>={Q:'换热量',dP_A:'A 侧压降',dP_B:'B 侧压降',T_out_A:'A 侧出口温度',T_out_B:'B 侧出口温度',
  energy_imbalance_rel:'能量不平衡率',u_A:'A 入口速度',u_B:'B 入口速度',T_in_A:'A 入口温度',T_in_B:'B 入口温度',P_in_A:'A 入口压力',P_in_B:'B 入口压力'}
export function formatMetric(m:Metric){
  if(m.value===null||m.status!=='available')return '未核实'
  const v=m.value
  if(m.unit==='Pa')return pressure(v)
  if(m.unit==='1')return Number((v*100).toPrecision(5))+' %'
  return (m.unit.startsWith('W')?heat(v):Number(v.toPrecision(6)))+' '+m.unit
}
export function FactLink({link,set,locate,inspect}:{link:FactRef;set?:FactSet;locate:(ref:FactRef)=>void;inspect?:Inspect}){
  const m=set&&resolveFact(set,link)
  if(!m||!set)return <>引用未核验</>
  const related=!['Q','energy_imbalance_rel'].includes(link.metric)
  const name='#'+set.runs[link.column].number+' '+metricName[link.metric]
  return <span className="fact-link">
    <button title={name+' · '+m.value+' '+m.unit} data-fact={link.metric} onClick={()=>locate(link)}>{formatMetric(m)}</button>
    {related&&<button aria-label={'在工作台查看'+name+'的相关场'} title="查看相关场，场值不等于汇总指标" disabled={!inspect}
      onClick={()=>inspect?.(set,link.column,link.metric)}><ArrowUpRight size={14}/></button>}
  </span>
}

type AnswerProps={block:Extract<Block,{text:string}>;sets:FactSet[];checked:Record<string,boolean>}
export function copiedAnswer({block,sets,checked}:AnswerProps){
  const text=block.segments?.map(part=>{
    if('text' in part)return part.text
    const ref=part.reference
    const set=sets.find(s=>s.seq===ref.seq&&s.seq<block.seq&&checked[evidenceKey(s)])
    const m=set&&resolveFact(set,ref)
    return set&&m?'#'+set.runs[ref.column].number+' '+metricName[ref.metric]+' '+formatMetric(m):'引用未核验'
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
