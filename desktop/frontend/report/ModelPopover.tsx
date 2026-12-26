import {useEffect,useLayoutEffect,useRef,useState,type CSSProperties} from 'react'
import {effortCommit} from './effort'
import {Check,ChevronDown,ChevronLeft,ChevronRight,Settings2} from 'lucide-react'
import {
  effortProfile,isModelReasoning,needsResponsesProtocol,resolveEffort,
  type ReasoningEffort,type Service,type Settings
} from './state'

type Props={
  data?:Settings
  busy:boolean
  docId?:string
  settings:()=>void
  choose:(service:Service)=>Promise<boolean>
  confirmChoice?:()=>void
  registerFlush?:(handle?:{flush:()=>Promise<boolean>|undefined;pending:()=>boolean})=>void
}

export function ModelPopover({data,busy,docId,settings,choose,confirmChoice,registerFlush}:Props){
  const current=data?.services.find(p=>p.service.provider_id===data.active)
  const service=current?.service
  const ready=!!current?.mask&&!!service?.model
  const activeModel=service?.models.find(m=>m.id===service.model)
  const capability=data?.tool_capability
  const restricted=capability?.allowed===false
  const showEffort=ready&&!restricted&&isModelReasoning(service,activeModel)
  const profile=showEffort&&service?effortProfile(service.provider_id,service.protocol,service.model):undefined
  const resolved=profile?resolveEffort(profile,activeModel?.reasoning_effort):undefined
  const protocolIssue=!capability&&ready&&needsResponsesProtocol(service,activeModel)

  const [open,setOpen]=useState(false)
  const [view,setView]=useState<'effort'|'models'>('effort')
  const [previewIdx,setPreviewIdx]=useState<number>(resolved?.index??0)
  const [dragging,setDragging]=useState(false)
  const [pos,setPos]=useState<{left:number;top:number}>()

  const triggerRef=useRef<HTMLButtonElement>(null)
  const popoverRef=useRef<HTMLDivElement>(null)
  const [commit]=useState(effortCommit)
  const draggingRef=useRef(false)
  const latestIdxRef=useRef<number>(resolved?.index??0)

  function rollback(){
    commit.cancel()
    draggingRef.current=false;setDragging(false)
    const idx=resolved?.index??0
    latestIdxRef.current=idx;setPreviewIdx(idx)
  }
  function closePopover(focusTrigger=false){
    void commit.flush()
    setOpen(false)
    if(focusTrigger)triggerRef.current?.focus()
  }
  useLayoutEffect(()=>{
    registerFlush?.({flush:()=>commit.flush(),pending:()=>commit.pending()})
    return ()=>registerFlush?.(undefined)
  },[registerFlush,commit])
  useLayoutEffect(()=>{
    rollback()
    return commit.cancel
  },[service?.provider_id,service?.model,service?.protocol,activeModel?.reasoning_effort,resolved?.index,docId,restricted])

  useEffect(()=>{
    void commit.flush()
    setOpen(false)
  },[docId])

  useEffect(()=>{
    if(!open)return
    setView(showEffort?'effort':'models')
    const idx=resolved?.index??0
    setPreviewIdx(idx)
    latestIdxRef.current=idx
  },[open,showEffort])

  useLayoutEffect(()=>{
    if(!open)return
    function place(){
      const trigger=triggerRef.current,pop=popoverRef.current
      if(!trigger||!pop)return
      const tr=trigger.getBoundingClientRect()
      const pr=pop.getBoundingClientRect()
      const margin=8
      const left=Math.max(margin,Math.min(tr.right-pr.width,window.innerWidth-pr.width-margin))
      const above=tr.top-pr.height-6
      const top=above>=margin?above:Math.max(margin,Math.min(tr.bottom+6,window.innerHeight-pr.height-margin))
      setPos({left,top})
    }
    place()
    window.addEventListener('resize',place)
    return ()=>window.removeEventListener('resize',place)
  },[open,view,service?.model,service?.provider_id])

  useEffect(()=>{
    if(!open)return
    const onPointerDown=(e:PointerEvent)=>{
      const target=e.target as Node
      if(!popoverRef.current?.contains(target)&&!triggerRef.current?.contains(target))closePopover()
    }
    const onKeyDown=(e:KeyboardEvent)=>{
      if(e.key==='Escape'){
        e.preventDefault()
        closePopover(true)
      }
    }
    window.addEventListener('pointerdown',onPointerDown)
    window.addEventListener('keydown',onKeyDown)
    return ()=>{window.removeEventListener('pointerdown',onPointerDown);window.removeEventListener('keydown',onKeyDown)}
  },[open])

  if(!ready||!service){
    return <div className="rp-model-select">
      <button type="button" className="rp-connect" data-settings="model" disabled={!data||busy} onClick={settings} title="模型与密钥">
        {current?.mask?'选择模型':'连接模型'}
      </button>
    </div>
  }

  const modelLabel=activeModel?.display_name||service.model
  const stops=profile?.stops??[]
  const clampedIdx=stops.length?Math.max(0,Math.min(previewIdx,stops.length-1)):0
  const previewStop=stops[clampedIdx]
  const displayStop=(open&&showEffort&&(dragging||commit.pending())?previewStop:undefined)??(resolved?.specified?resolved.stop:undefined)
  const ratio=stops.length>1?clampedIdx/(stops.length-1):0

  function commitEffort(idx:number,immediate=false){
    commit.cancel()
    if(!service||!profile)return
    const stop=profile.stops[idx]
    if(!stop)return
    const changed=activeModel?.reasoning_effort!==stop.value||!resolved?.specified
    if(!changed){confirmChoice?.();return}
    const models=service.models.map(m=>m.id===service.model?{...m,reasoning:true,reasoning_effort:stop.value as ReasoningEffort}:m)
    void commit.submit(()=>choose({...service,models}),rollback,immediate)
  }

  const configuredProviders=(data?.services??[]).filter(p=>p.mask&&p.service.models.length>0)

  return <div className="rp-model-select">
    <button type="button" ref={triggerRef} className="rp-model-pill" data-model-pill
      data-provider={service.provider_id}
      data-open={open||undefined} aria-expanded={open} aria-haspopup="dialog"
      disabled={busy}
      title={`${service.display_name} · ${modelLabel}${displayStop?' · '+displayStop.label:''}`}
      onClick={()=>{if(open)closePopover();else setOpen(true)}}>
      <i/>
      <span className="rp-pill-name">{modelLabel}</span>
      {restricted?<em className="rp-pill-effort">工具受限</em>:resolved&&<em className="rp-pill-effort" data-effort-label>{displayStop?.short??'未指定'}</em>}
      <ChevronDown className="rp-pill-chevron"/>
    </button>
    {open&&<div ref={popoverRef} className="rp-model-popover" data-model-popover data-view={view}
      role="dialog" aria-label={view==='effort'?'模型与思考强度':'切换模型'}
      style={pos?{left:pos.left,top:pos.top}:{visibility:'hidden'}}>
      {restricted&&<p role="status" className="rp-effort-warn">
        <span>{capability.reason||'当前模型不能使用工具'} {capability.fix_hint}</span>
        <button onClick={()=>{closePopover();settings()}}>去设置</button>
      </p>}
      {view==='effort'&&profile&&previewStop?<>
        <div className="rp-effort-head">
          <strong className="rp-effort-title" data-effort-title>{previewStop.label}</strong>
          <button type="button" className="rp-effort-model" data-open-models onClick={()=>{void commit.flush();setView('models')}}>
            <span>{modelLabel}</span><ChevronRight size={14}/>
          </button>
        </div>
        <div className={dragging?'rp-effort-slider dragging':'rp-effort-slider'}
          style={{'--effort-ratio':String(ratio)} as CSSProperties}>
          <div className="rp-effort-track" aria-hidden="true">
            {clampedIdx>0&&<div className="rp-effort-fill"/>}
            {stops.map((s,i)=>{
              const p=stops.length>1?i/(stops.length-1):0
              return <span key={s.value}
                className={i<clampedIdx?'rp-effort-dot filled':'rp-effort-dot'}
                style={{'--dot-ratio':String(p)} as CSSProperties}/>
            })}
            <span className="rp-effort-thumb"/>
          </div>
          <input type="range" data-effort-range min={0} max={stops.length-1} step={1}
            value={clampedIdx} disabled={busy}
            aria-label="思考强度" aria-valuetext={previewStop.label}
            onPointerDown={e=>{
              commit.cancel();draggingRef.current=true;setDragging(true)
              try{e.currentTarget.setPointerCapture(e.pointerId)}catch{/* synthetic test event */}
            }}
            onChange={e=>{
              const next=Number(e.target.value)
              latestIdxRef.current=next
              setPreviewIdx(next)
              if(!draggingRef.current)commitEffort(next)
            }}
            onPointerUp={()=>{
              if(!draggingRef.current)return
              draggingRef.current=false
              setDragging(false)
              commitEffort(latestIdxRef.current,true)
            }}
            onBlur={()=>{if(!draggingRef.current)void commit.flush()}}
            onPointerCancel={rollback}
            onLostPointerCapture={()=>{if(draggingRef.current)rollback()}}/>
        </div>
        <div className="rp-effort-scale" aria-hidden="true">
          <span>{stops[0].short}</span>
          <span>{stops[stops.length-1].short}</span>
        </div>
        {protocolIssue?<p className="rp-effort-warn">
          <span>需 OpenAI Responses 协议</span>
          <button type="button" onClick={()=>{closePopover();settings()}}>去切换</button>
        </p>:resolved?.legacyConflict?<p className="rp-effort-note">
          原配置「{resolved.legacyConflict}」不适用当前协议，请重选
        </p>:null}
      </>:<>
        <div className="rp-model-list-head">
          {showEffort&&<button type="button" className="rp-popover-back" data-back-effort onClick={()=>setView('effort')}>
            <ChevronLeft size={14}/>思考强度
          </button>}
          <strong>切换模型</strong>
        </div>
        <div className="rp-model-list">
          {configuredProviders.map(({service:s})=><div key={s.provider_id} className="rp-model-group">
            <small>{s.display_name}</small>
            {s.models.map(m=>{
              const active=s.provider_id===service.provider_id&&m.id===service.model
              return <button type="button" key={m.id}
                className={active?'rp-model-option active':'rp-model-option'}
                disabled={busy} data-switch-model={`${s.provider_id}:${m.id}`}
                aria-current={active?'true':undefined}
                onClick={()=>{
                  setOpen(false)
                  if(active)confirmChoice?.()
                  else void choose({...s,model:m.id})
                }}>
                <span className="rp-model-option-name">{m.display_name}</span>
                {isModelReasoning(s,m)&&<em className="rp-model-option-tag">推理</em>}
                {active&&<Check size={14} className="rp-model-option-check"/>}
              </button>
            })}
          </div>)}
        </div>
      </>}
      <div className="rp-popover-foot">
        <button type="button" className="rp-popover-settings" data-settings="model" onClick={()=>{closePopover();settings()}}>
          <Settings2 size={14}/>模型与密钥设置…
        </button>
      </div>
    </div>}
  </div>
}
