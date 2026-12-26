import {ArrowUp,ChevronDown,History,SlidersHorizontal,Square} from 'lucide-react'
import type {Listing} from '../workbench/historyState'
import {canSend,reference,type Reference} from './protocol'
import {effortOptions,isModelReasoning,type ReasoningEffort} from './state'
import type {Flow} from './useReport'

type Props={flow:Flow;settings:()=>void;openMemory:()=>void;history:Listing;more:()=>void;home:boolean;locked:boolean;offline:boolean}
const prompts=[
  ['空气 2D 基础算例','用空气 2D 预设生成算例'],
  ['上海 2D 空气–水换热算例','用上海 2D 计算，149 ℃ 的空气以 22 m/s、27 ℃ 的水']
]
export function Composer({flow,settings,openMemory,history,more,home,locked,offline}:Props){
  const {draft:{direct,text,references:refs},compose}=flow
  const pick=(references:Reference[])=>compose({references})
  const {data,busy,stream}=flow
  const current=data?.services.find(p=>p.service.provider_id===data.active)
  const service=current?.service
  const ready=!!current?.mask&&!!service?.model
  const activeModel=service?.models.find(m=>m.id===service.model)
  const showEffort=ready&&isModelReasoning(service,activeModel)
  const efforts=showEffort&&service?effortOptions(service.provider_id,service.model,activeModel?.reasoning_effort):[]
  const sweepLock=flow.sweepBusy&&flow.sweepRuntime?.thread_id===flow.doc?.id
  const disabled=offline||busy||sweepLock||!ready||!text.trim()
  function submit(){
    if(disabled)return
    void flow.send(text.trim(),refs,direct&&!locked)
  }
  const rows=history.items.filter(v=>['paused','completed'].includes(v.state)&&!refs.some(r=>r.number===v.number))
  const noRefs=!rows.length&&!history.next_cursor
  return <>
    <div className="rp-composer">
      {refs.length>0&&<div className="rp-chips">{refs.map(r=><button key={r.job_id} onClick={()=>pick(refs.filter(i=>i!==r))}>#{r.number} ×</button>)}
        {refs.length>=2&&<button data-compare disabled={refs.some(r=>history.items.some(v=>v.job_id===r.job_id&&v.state!=='completed'))||!!flow.card||busy||offline||locked||refs.length>4}
          title="选择 2–4 个已完成运行，首项为基准，无需连接模型" onClick={()=>void flow.compare(refs)}>本地对比</button>}</div>}
      <textarea data-prompt value={text} aria-label="描述算例" maxLength={4000} disabled={sweepLock}
        placeholder={sweepLock?'当前报告正在执行参数扫描，请等待完成或点击「停止扫描」…':ready?'描述入口条件、工质和几何，或引用运行历史进行对比与参数扫描…':'连接模型后，输入工质、温度和流速等计算条件…'}
        onChange={e=>compose({text:e.target.value})} onKeyDown={e=>{if(canSend(e.nativeEvent)){e.preventDefault();submit()}}}/>
      <div>
        <div className="rp-model-select">
        <button className="rp-connect" data-settings="model" disabled={!data||busy} onClick={settings} title="模型与密钥">
          {ready&&service?<><i/><span>{service.display_name} · {service.model}</span></>:current?.mask?'选择模型':'连接模型'}
        </button>
        {ready&&service&&<label><ChevronDown/><select aria-label="快捷切换模型" disabled={busy}
          value={JSON.stringify([service.provider_id,service.model])} onChange={e=>{
            const [id,model]=JSON.parse(e.target.value)
            const target=data?.services.find(p=>p.service.provider_id===id&&p.mask)
            if(target)void flow.choose({...target.service,model})
          }}>
          {data?.services.filter(p=>p.mask).map(({service:s})=><optgroup key={s.provider_id} label={s.display_name}>
            {s.models.map(m=><option key={m.id} value={JSON.stringify([s.provider_id,m.id])}>{m.display_name}{m.reasoning?' · 推理':''}</option>)}
          </optgroup>)}
        </select></label>}
        </div>
        {showEffort&&service&&<select className="rp-effort-select" data-reasoning-effort aria-label="思考强度"
          disabled={busy} value={activeModel?.reasoning_effort??''}
          title={service.protocol==='openai_chat_completions'&&service.provider_id==='openai'
            ?'调整当前推理模型的思考强度（若使用 max 建议在设置中切至 OpenAI Responses 协议）'
            :'调整当前推理模型的思考强度；选默认则不传参由服务端决定'}
          onChange={e=>{
            const next=(e.target.value||undefined) as ReasoningEffort|undefined
            const models=service.models.map(m=>m.id===service.model?{...m,reasoning:true,reasoning_effort:next}:m)
            void flow.choose({...service,models})
          }}>
          {efforts.map(o=><option key={o.value} value={o.value}>思考 · {o.label}</option>)}
        </select>}
        <label className="rp-refer" title={noRefs?'完成计算后可引用':undefined}><History/>引用历史<select aria-label="引用历史" value="" disabled={noRefs||busy||refs.length>=8} onChange={e=>{
          const item=rows.find(r=>r.job_id===e.target.value)
          if(item)pick([...refs,reference(item)])
          if(e.target.value==='more')more()
        }}>
          <option value="" disabled>{rows.length?'选择要引用的历史':'暂无可引用记录'}</option>
          {rows.map(r=><option key={r.job_id} value={r.job_id}>#{r.number} {r.label}{r.state==='paused'?' · 已暂停':''}</option>)}
          {history.next_cursor&&<option value="more">加载更多…</option>}
        </select></label>
        <button type="button" className="rp-memory-btn" data-memory disabled={busy}
          title="编辑显式工程偏好（v1/harness/memory.md），仅影响表达与分析重点" onClick={openMemory}>
          <SlidersHorizontal size={14}/>工程偏好{(flow.contextStats
            ?flow.contextStats.memory_enabled&&flow.contextStats.memory_bytes>0&&!flow.contextStats.memory_warning
            :flow.memory?.enabled&&flow.memory.health==='ok'&&flow.memory.content.trim().length>0)?' · 已启用':''}
        </button>
        <div className="grow"/>
        <select data-policy aria-label="求解确认策略" value={direct&&!locked?'auto':'ask'} disabled={busy||locked} onChange={e=>compose({direct:e.target.value==='auto'})}>
          <option value="ask">求解前确认</option><option value="auto">自动求解</option>
        </select>
        {stream?<button className="danger" data-abort onClick={flow.stop}><Square/>停止生成</button>:
          <button className="primary" data-send aria-label="发送" onClick={submit} disabled={disabled}><ArrowUp/></button>}
      </div>
    </div>
    {home&&ready&&<div className="rp-examples">{prompts.map(([label,value])=><button key={label} onClick={()=>{compose({text:value});document.querySelector<HTMLTextAreaElement>('[data-prompt]')?.focus()}}>{label}</button>)}</div>}
  </>
}
