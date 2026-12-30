import {useLayoutEffect,useMemo,useState} from 'react'
import {ArrowUp,ChevronDown,History,Square} from 'lucide-react'
import type {Listing} from '../workbench/historyState'
import {ModelPopover} from './ModelPopover'
import {canSend,reference,pickLabel,sourceIdentity,type Reference} from './protocol'
import type {Flow} from './useReport'

type Props={flow:Flow;settings:()=>void;history:Listing;more:()=>void;home:boolean;locked:boolean;offline:boolean}
const prompts=[
  ['空气 2D 基础算例','用空气 2D 预设生成算例'],
  ['上海 2D 空气–水换热算例','用上海 2D 计算，149 ℃ 的空气以 22 m/s、27 ℃ 的水']
]
const extras=[
  ['上海 2D sCO₂–水','用上海 2D 预设，把 A 侧换成 sCO2，入口绝压 10 MPa，温度 360 K，速度 0.3 m/s，B 侧保持水。'],
  ['三点扫描','用上海 2D 预设，扫描 A 侧入口速度，分别取 15 m/s、20 m/s、25 m/s，共 3 点。']
]
export function Composer({flow,settings,history,more,home,locked,offline}:Props){
  const [local,change]=useState(flow.draft)
  useLayoutEffect(()=>change(flow.draft),[flow.draft])
  const {direct,text,references:refs,selected_picks:picks,selected_studies:studies}=local
  const studyScope=!!(picks.length||studies.length)
  const compose=(patch:Parameters<Flow['compose']>[0])=>change(flow.compose(patch))
  const pick=(references:Reference[])=>compose({references})
  const {data,busy,stream}=flow
  const current=data?.services.find(p=>p.service.provider_id===data.active)
  const service=current?.service
  const ready=!!current?.mask&&!!service?.model&&data?.tool_capability?.allowed!==false
  const sweepLock=flow.sweepBusy
  function example(value:string){
    compose({text:value,direct:false})
    document.querySelector<HTMLTextAreaElement>('[data-prompt]')?.focus()
  }
  const disabled=offline||busy||sweepLock||!!flow.sweepCard||!!flow.studyCard||!ready||!text.trim()
  function submit(){
    if(disabled)return
    void flow.send(text.trim(),refs,direct&&!locked&&!studyScope)
  }
  const rows=useMemo(()=>history.items.filter(v=>['paused','completed'].includes(v.state)&&!refs.some(r=>r.number===v.number)),[history.items,refs])
  const noRefs=!rows.length&&!history.next_cursor
  return <>
    {flow.sweepCard&&<div className="sweep-pending">请先批准或放弃待审扫描，再更改报告。
      <button disabled={busy} onClick={flow.dismissSweep} data-discard-sweep>放弃扫描计划</button></div>}
    <div className="rp-composer">
      {refs.length>0&&<div className="rp-chips">{refs.map(r=><button key={r.job_id} onClick={()=>pick(refs.filter(i=>i!==r))}>#{r.number} ×</button>)}
        {refs.length>=2&&<button data-compare disabled={refs.some(r=>history.items.some(v=>v.job_id===r.job_id&&v.state!=='completed'))||!!flow.card||!!flow.sweepCard||!!flow.studyCard||busy||offline||locked||refs.length>4}
          title="选择 2–4 个已完成运行，首项为基准，无需连接模型" onClick={()=>void flow.compare(refs)}>本地对比</button>}</div>}
      {picks.length>0&&<div className="rp-study-picks">{picks.map((r,i)=>{
        const ref=r.pick.key.ref,tag=JSON.stringify(ref),n=studies.findIndex(v=>JSON.stringify(v)===tag)
        return <div key={sourceIdentity(r)} data-study-chip>
          <button type="button" aria-label={'移除 '+pickLabel(r)} onClick={()=>{
            const rest=picks.filter(x=>x!==r)
            compose({selected_picks:rest,selected_studies:rest.some(x=>JSON.stringify(x.pick.key.ref)===tag)?studies:studies.filter((_,j)=>j!==n)})
          }}>pick{i+1} · {pickLabel(r)} ×</button>
          <label><input type="checkbox" checked={n!==-1} onChange={()=>compose({selected_studies:n===-1?[...studies,ref]:studies.filter((_,j)=>j!==n)})}/>
            {n===-1?'允许读取研究摘要及基准':'基准 study'+(n+1)}</label>
        </div>
      })}<small>发送后才会核验并引用所选数据。研究任务均需人工批准。可输入「离线预览 pick1，采样=24×12×12，最小壁厚=1 mm」。</small></div>}
      <textarea data-prompt value={text} aria-label="描述算例" maxLength={4000} disabled={sweepLock}
        placeholder={sweepLock?'当前报告正在执行参数扫描，请等待完成或点击「停止扫描」…':ready?'描述入口条件、工质和几何，或引用运行历史进行对比与参数扫描…':'连接模型后，输入工质、温度和流速等计算条件…'}
        onChange={e=>compose({text:e.target.value})} onKeyDown={e=>{if(canSend(e.nativeEvent)){e.preventDefault();submit()}}}/>
      <div>
        <select data-policy aria-label="求解确认策略" value={direct&&!locked&&!studyScope?'auto':'ask'} disabled={busy||locked||studyScope} onChange={e=>compose({direct:e.target.value==='auto'})}>
          <option value="ask">求解前确认</option><option value="auto">自动求解</option>
        </select>
        <label className="rp-refer" title={noRefs?'完成计算后可引用':undefined}><History/>引用历史<select aria-label="引用历史" value="" disabled={noRefs||busy||refs.length>=8} onChange={e=>{
          const item=rows.find(r=>r.job_id===e.target.value)
          if(item)pick([...refs,reference(item)])
          if(e.target.value==='more')more()
        }}>
          <option value="" disabled>{rows.length?'选择要引用的历史':'暂无可引用记录'}</option>
          {rows.map(r=><option key={r.job_id} value={r.job_id}>#{r.number} {r.label}{r.state==='paused'?' · 已暂停':''}</option>)}
          {history.next_cursor&&<option value="more">加载更多…</option>}
        </select></label>
        <div className="grow"/>
        <ModelPopover data={data} busy={busy} docId={flow.doc?.id} settings={settings} choose={flow.choose} confirmChoice={flow.confirmChoice} registerFlush={flow.registerEffortFlush}/>
        {stream?<button className="danger" data-abort onClick={flow.stop}><Square/>停止生成</button>:
          <button className="primary" data-send aria-label="发送" onClick={submit} disabled={disabled}><ArrowUp/></button>}
      </div>
    </div>
    {home&&ready&&<div className="rp-examples">
      {prompts.map(([label,value])=><button key={label} onClick={()=>example(value)}>{label}</button>)}
      <button popoverTarget="extra-examples" aria-haspopup="menu">更多示例<ChevronDown/></button>
      <div id="extra-examples" popover="auto" role="menu">{extras.map(([label,value])=>
        <button key={label} role="menuitem" onClick={e=>{e.currentTarget.parentElement!.hidePopover();example(value)}}>{label}</button>)}</div>
    </div>}
  </>
}
