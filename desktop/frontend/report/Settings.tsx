import {useEffect,useImperativeHandle,type Ref,useMemo,useRef,useState} from 'react'
import {Check,Download,Eye,EyeOff,Plus,Search,Settings2,X} from 'lucide-react'
import {invoke} from '@tauri-apps/api/core'
import {compute,previewThreads,overCapacity,type ComputeView} from '../computeClient'
import {settings} from '../bridge'
import {MemoryPanel,type MemoryHandle} from './Memory'
import type {MemoryView} from './protocol'
import {addModels,builtin,credential,customService,effortProfile,guessReasoning,isModelReasoning,isNonChatModel,needsResponsesProtocol,resolveEffort,type Model,type Service,type Settings as Data} from './state'

export type SettingsTab='models'|'memory'|'compute'
type Props={
  shape?:number[]
  data?:Data
  update:(p:Data,confirm?:boolean)=>void
  initialTab?:SettingsTab
  memory?:MemoryView
  appBusy?:boolean
  onSavedMemory?:(view:MemoryView)=>Promise<void>|void
  close:()=>void
}
const blank:Model={id:'',display_name:'',reasoning:false}
type Panel={ref:Ref<MemoryHandle>;close:()=>void}
const pages={models:'模型与密钥',memory:'工程偏好',compute:'计算'}
export function Settings({shape,data,update,initialTab='models',memory,appBusy=false,onSavedMemory,close}:Props){
  const modal=useRef<HTMLDialogElement>(null)
  const models=useRef<MemoryHandle>(null),preferences=useRef<MemoryHandle>(null),threads=useRef<MemoryHandle>(null)
  const [tab,setTab]=useState<SettingsTab>(initialTab)
  function leave(proceed:()=>void){
    const panel={models,memory:preferences,compute:threads}[tab].current
    if(panel)panel.guard(proceed)
    else proceed()
  }
  useEffect(()=>{
    const d=modal.current!,previous=document.activeElement
    d.showModal()
    d.querySelector<HTMLButtonElement>('[aria-selected=true]')?.focus()
    return ()=>{d.close();if(previous instanceof HTMLElement&&previous.isConnected)previous.focus()}
  },[])
  return <dialog className={'rp-modal settings-dialog '+tab+'-dialog'} ref={modal} aria-labelledby="settings-title"
    onCancel={e=>{e.preventDefault();leave(close)}}>
    <div className="rp-modal-head">
      <Settings2/><h2 id="settings-title">设置</h2>
      <div className="rp-settings-tabs" role="tablist" aria-label="设置分类" onKeyDown={e=>{
        if(e.key!=='ArrowLeft'&&e.key!=='ArrowRight')return
        e.preventDefault()
        const tabs=[...e.currentTarget.querySelectorAll('button')]
        tabs[(tabs.indexOf(e.target as HTMLButtonElement)+(e.key==='ArrowLeft'?2:1))%3].focus()
      }}>
        {(Object.keys(pages) as SettingsTab[]).map(key=><button type="button" role="tab" key={key}
          data-settings-tab={key} tabIndex={tab===key?0:-1} aria-selected={tab===key} onClick={()=>{if(key!==tab)leave(()=>setTab(key))}}>{pages[key]}</button>)}
      </div>
      <button aria-label="关闭" onClick={()=>leave(close)}><X/></button>
    </div>
    {tab==='models'&&(!data?<p role="status">正在读取模型设置…</p>:data.services.some(p=>p.service.provider_id===data.active)?
      <ModelsPanel ref={models} data={data} update={update} close={close}/>:<p role="alert">模型设置暂不可用，请检查本地服务后重试。</p>)}
    {tab==='memory'&&<MemoryPanel ref={preferences} initial={memory} busy={appBusy} onSaved={onSavedMemory??(()=>{})} close={close}/>}
    {tab==='compute'&&<ComputePanel shape={shape} ref={threads} close={close}/>}
  </dialog>
}

const valueOf=(v:ComputeView)=>v.choice.mode==='auto'?'auto':String(v.choice.threads)
function Allocation({shape,version}:{shape:number[];version:number}){
  const cells=shape.reduce((n,k)=>n*k,1),dim=shape.length
  const [text,show]=useState('')
  useEffect(()=>{
    let live=true
    show('正在核对预计分配…')
    void previewThreads(cells,dim).then(v=>{
      if(live)show('预计分配 '+v.effective_threads+' 线程')
    }).catch(()=>{if(live)show('预计分配待核验')})
    return ()=>{live=false}
  },[cells,dim,version])
  return <span>{shape.join(' × ')} · {text}</span>
}
function ComputePanel({ref,close,shape}:Panel&{shape?:number[]}){
  const [disk,setDisk]=useState<ComputeView>()
  const [choice,select]=useState('auto')
  const [error,fail]=useState(''),[saving,saveBusy]=useState(false)
  const [notice,notify]=useState(''),[reload,again]=useState(0)
  const [pending,ask]=useState<{proceed:()=>void}>()
  const dirty=disk&&valueOf(disk)!==choice
  const exceeded=!!disk&&overCapacity(disk)
  const invalidChoice=!!disk&&choice!=='auto'&&Number(choice)>disk.max_threads
  function guard(proceed:()=>void){
    if(saving)return
    if(dirty)ask({proceed})
    else proceed()
  }
  useImperativeHandle(ref,()=>({guard}))
  useEffect(()=>{
    let live=true
    fail('');setDisk(undefined);notify('')
    void compute().then(v=>{if(live){setDisk(v);select(valueOf(v))}}).catch(e=>{if(live)fail(String(e))})
    return ()=>{live=false}
  },[reload])
  async function save(proceed?:()=>void){
    if(!disk||!dirty||invalidChoice||saving)return
    fail('');notify('');saveBusy(true)
    try{
      const v=await compute({action:'save',expected_revision:disk.revision,
        choice:choice==='auto'?{mode:'auto'}:{mode:'manual',threads:Number(choice)}})
      setDisk(v);select(valueOf(v));notify('计算设置已保存')
      window.dispatchEvent(new Event('tm1-compute-changed'))
      proceed?.()
    }catch(e){ask(undefined);fail(String(e))}finally{saveBusy(false)}
  }
  return <>
    <div className="rp-scroll"><fieldset className="rp-form compute-form" disabled={saving||!!pending}>
      {disk?<><label>计算线程<select data-compute-threads value={choice} onChange={e=>{select(e.target.value);notify('')}}>
        <option value="auto">自动 · 最多 {disk.auto_threads} 线程</option>
        {Array.from({length:disk.max_threads},(_,i)=><option key={i} value={i+1}>{i+1}</option>)}
        {exceeded&&disk.choice.mode==='manual'&&<option value={String(disk.choice.threads)} disabled>{disk.choice.threads}（超出本机当前可用上限 {disk.max_threads}）</option>}
      </select></label>
      {exceeded&&disk.choice.mode==='manual'&&<p role="alert">当前已保存手动 {disk.choice.threads} 线程，超出本机可用上限 {disk.max_threads} 线程；新计算和参数扫描暂无法启动，请切换为自动或不超过 {disk.max_threads} 线程并保存。</p>}
      <p>本机可用 {disk.max_threads} 线程</p>
      <p>{dirty?'保存后重新核对预计分配':shape&&!exceeded?<Allocation shape={shape} version={disk.revision}/>:'打开有效算例后查看预计分配'}</p>
      <p>用于下一次计算或下一批扫描。续算沿用原任务设置</p></>:!error&&<p role="status">正在读取计算设置…</p>}
      {error&&<div role="alert">计算设置不可用。{error}
        <button onClick={()=>guard(()=>again(v=>v+1))}>重新读取</button></div>}
    </fieldset></div>
    {pending?<div className="rp-actions" role="alert"><span>计算设置尚未保存</span>
      <button disabled={saving||invalidChoice} onClick={()=>void save(pending.proceed)}>保存并继续</button>
      <button autoFocus disabled={saving} onClick={()=>ask(undefined)}>继续编辑</button>
      <button data-discard disabled={saving} className="danger" onClick={()=>{ask(undefined);pending.proceed()}}>放弃更改</button>
    </div>:<div className="rp-actions"><span role="status">{notice}</span>
      <button disabled={saving} onClick={()=>guard(close)}>{notice?'关闭':'取消'}</button>
      <button className="primary" data-save-compute disabled={saving||!dirty||invalidChoice} onClick={()=>void save()}><Check/>保存</button>
    </div>}
  </>
}

export function ComputeLimit({shape}:{shape?:number[]}){
  const [view,setView]=useState<ComputeView>()
  useEffect(()=>{
    let ticket=0
    function refresh(){
      const id=++ticket
      setView(undefined)
      void compute().then(v=>{if(ticket===id)setView(v)}).catch(()=>{})
    }
    refresh()
    window.addEventListener('tm1-compute-changed',refresh)
    return ()=>{ticket++;window.removeEventListener('tm1-compute-changed',refresh)}
  },[])
  const limit=view?.cpu_limit
  return <small data-expected-threads={limit}>{!view?'线程上限待核对':overCapacity(view)?`已设 ${view.cpu_limit} 线程（超可用上限 ${view.max_threads}，请先在设置中调整）`:(view.choice.mode==='auto'?'自动 · 最多 ':'手动 · 最多 ')+view.cpu_limit+' 线程'}
    {shape&&view&&!overCapacity(view)&&<> · <Allocation shape={shape} version={view.revision}/></>}</small>
}

function ModelsPanel({ref,data,update,close}:Panel&{data:Data;update:Props['update']}){
  const secret=useRef<HTMLInputElement>(null)
  const rows=[...data.services].sort((a,b)=>Number(builtin(b.service.provider_id))-Number(builtin(a.service.provider_id)))
  const [s,set]=useState(()=>rows.find(p=>p.service.provider_id===data.active)!.service)
  const id=s.provider_id,custom=!builtin(id),saved=credential(s,data)
  const [reveal,expose]=useState(false),[busy,wait]=useState(false),[error,fail]=useState('')
  const [deleting,confirm]=useState(''),[editing,edit]=useState<Model>()
  const [choices,show]=useState<{total:number;items:string[]}>(),[checked,mark]=useState<string[]>([])
  const [query,setQuery]=useState(''),[hideNonChat,setHideNonChat]=useState(true)
  const [leave,ask]=useState<{proceed:()=>void}>()
  const [removed,undo]=useState<Pick<Service,'models'|'model'>>()
  const current=data.services.find(p=>p.service.provider_id===id)
  const oldKey=current?.credential_id
  const request=useRef(''),original=useRef('')
  const changed=JSON.stringify(current?.service??customService(id))!==JSON.stringify(s)
  function guard(proceed:()=>void){
    if(busy)return
    if(changed||secret.current?.value||editing||checked.length)ask({proceed})
    else proceed()
  }
  function clear(){if(secret.current)secret.current.value='';expose(false)}
  function patch(fields:Partial<Service>){
    if(fields.models||fields.model)undo(undefined)
    set({...s,...fields});fail('');confirm('')
    if(fields.base_url!==undefined){clear();show(undefined);setQuery('')}
  }
  function choose(value:Service){
    clear();undo(undefined);set(value);edit(undefined);fail('');confirm('');show(undefined);mark([]);setQuery('');setHideNonChat(true)
  }
  useImperativeHandle(ref,()=>({guard(proceed){
    if(request.current){void invoke('report_abort',{requestId:request.current});return}
    if(leave)ask(undefined)
    else guard(proceed)
  }}))
  function cancel(){
    if(request.current)void invoke('report_abort',{requestId:request.current})
    else guard(()=>{clear();close()})
  }
  async function customTab(){
    if(busy)return
    wait(true)
    try{choose(customService(await invoke<string>('report_settings',{action:{kind:'new_id'}})))}
    catch(e){fail(String(e))}finally{wait(false)}
  }
  async function save(remove?:string,proceed=close){
    if(busy)return
    wait(true);fail('')
    const action=remove&&remove!=='key'?{kind:'remove',provider_id:remove}:{kind:'save',service:s,delete_key:remove==='key'}
    const pending=settings(action,remove?undefined:secret.current?.value||undefined)
    clear()
    try{
      const next=await pending
      const confirms=remove==='key'?s.provider_id===data.active:remove?remove===data.active:s.provider_id===next.active
      update(next,confirms)
      if(!remove){ask(undefined);proceed();return}
      choose(next.services.find(p=>p.service.provider_id===next.active)!.service)
    }catch(e){ask(undefined);fail(String(e))}finally{wait(false);confirm('')}
  }
  async function fetchList(){
    if(busy)return
    if(!saved?.mask&&!secret.current?.value){
      fail('请填写此服务的 API 密钥。');return
    }
    wait(true);fail('');mark([]);setQuery('');setHideNonChat(true)
    let persisted=false
    try{
      let activeModels=s.models
      if(changed||secret.current?.value){
        const pending=settings({kind:'save',service:s,delete_key:false},secret.current?.value||undefined)
        clear()
        const next=await pending
        update(next,id===next.active)
        persisted=true
        const savedService=next.services.find(p=>p.service.provider_id===id)!.service
        activeModels=savedService.models
        choose(savedService)
      }
      request.current=crypto.randomUUID()
      const result=await invoke<string[]>('fetch_models',{providerId:id,requestId:request.current})
      const existing=new Set(activeModels.map(m=>m.id))
      const items=result.filter(model=>!existing.has(model))
      const hasChat=items.some(m=>!isNonChatModel(m))
      setHideNonChat(hasChat&&items.some(isNonChatModel))
      show({total:result.length,items})
    }catch(e){fail((persisted?'本地设置已保存，获取模型失败。':'')+String(e))}finally{request.current='';wait(false)}
  }
  function add(models:Model[]){
    patch(addModels(s,models));edit(undefined);show(undefined);mark([]);setQuery('')
  }
  const fetched=useMemo(()=>{
    if(!choices)return undefined
    const needle=query.trim().toLowerCase()
    const nonChatCount=choices.items.filter(isNonChatModel).length
    const canHide=nonChatCount>0&&nonChatCount<choices.items.length
    const effectiveHide=canHide&&hideNonChat&&!needle
    const visible=choices.items.filter(m=>{
      if(effectiveHide&&isNonChatModel(m))return false
      return !needle||m.toLowerCase().includes(needle)
    })
    return {visible,nonChatCount,canHide,effectiveHide}
  },[choices,query,hideNonChat])
  const invalid=busy||!!deleting||!!editing||!!choices||custom&&(!s.trusted||!s.display_name.trim()||!s.base_url)
  return <>
    <div className="rp-scroll">
      <fieldset disabled={busy||!!leave} className="rp-form">
        <div className="rp-providers" aria-label="提供商列表">{rows.map(p=>{
          const item=p.service,k=item.provider_id
          return <div key={k} className={id===k?'rp-picked':''}>
            <button data-provider={k} aria-pressed={id===k} onClick={()=>{if(id!==k)guard(()=>choose(item))}} title={item.display_name}>
              <strong>{item.display_name}</strong>{data.active===k&&<small>当前</small>}
              <span data-health-key={p.health}>{p.mask?'已配置':p.credential_id?'需更换':'未配置'}</span>
            </button>
            {!builtin(k)&&(deleting===k?<><button onClick={()=>confirm('')}>取消</button>
              <button className="danger" data-confirm-provider onClick={()=>guard(()=>save(k))}>确认删除</button></>:
              <button className="danger" data-remove-provider={k} onClick={()=>confirm(k)}>删除</button>)}
          </div>
        })}</div>
        <button className="rp-new-service" data-provider="new" onClick={()=>guard(customTab)}><Plus/>新增自定义 API</button>
        {custom&&<label>服务名称<input data-display value={s.display_name} placeholder="例如：实验室模型" onChange={e=>patch({display_name:e.target.value})}/></label>}
        {(custom||id==='openai')&&<label>API 协议<select data-protocol value={s.protocol} onChange={e=>patch({protocol:e.target.value as Service['protocol']})}>
          <option value="openai_chat_completions">OpenAI Chat Completions</option><option value="openai_responses">OpenAI Responses</option></select></label>}
        {custom&&<>
          <label>API 地址<input data-base value={s.base_url} placeholder="https://…" onChange={e=>patch({base_url:e.target.value,trusted:false})}/></label>
          <label className="rp-trust"><input type="checkbox" checked={s.trusted} onChange={e=>patch({trusted:e.target.checked})}/>我信任此 HTTPS 地址，将为它单独录入密钥</label>
        </>}
        <div className="rp-secret">
          <label>API 密钥<input ref={secret} data-secret type={reveal?'text':'password'} autoComplete="new-password" spellCheck={false}
            autoCapitalize="off" maxLength={2048} placeholder={saved?.mask?'留空保持不变':'输入 API 密钥'}/></label>
          <button aria-label={reveal?'隐藏密钥':'显示密钥'} onClick={()=>expose(!reveal)}>{reveal?<EyeOff/>:<Eye/>}</button>
        </div>
        {oldKey&&<div className="rp-key">{deleting==='key'?<>
          <span>删除已保存的 API 密钥？</span><button onClick={()=>confirm('')}>取消</button>
          <button className="danger" data-confirm-delete onClick={()=>save('key')}>确认删除</button></>:<>
          <span data-mask>{saved?.mask?'已加密保存 '+saved.mask:saved?'密钥不可用，请重新录入':'地址已更改，请单独录入密钥'}</span>
          <button className="danger" data-delete-key disabled={!!editing||!!choices} onClick={()=>confirm('key')}>删除密钥</button></>}</div>}
        <div className="rp-model-row">
          <label>当前模型<select disabled={!!editing||!!choices} data-model value={s.model} onChange={e=>patch({model:e.target.value})}>
            {!s.models.length&&<option value="">请先获取可用模型或手动添加</option>}
            {s.models.map(m=><option key={m.id} value={m.id}>{m.display_name}{isModelReasoning(s,m)?` · 推理${m.reasoning_effort?' ('+m.reasoning_effort+')':''}`:''}</option>)}
          </select></label>
          {s.model&&<button disabled={!!editing||!!choices} onClick={()=>{
            original.current=s.model
            const found=s.models.find(m=>m.id===s.model)
            edit(found?{...found,reasoning:isModelReasoning(s,found)}:undefined)
          }}>编辑</button>}
          {s.model&&<button disabled={!!editing||!!choices} className="danger" onClick={()=>{
            const models=s.models.filter(m=>m.id!==s.model)
            patch({models,model:models[0]?.id??''});undo({models:s.models,model:s.model});edit(undefined)
          }}>移除</button>}
        </div>
        {removed&&!editing&&<div role="status">已移除 {removed.model||'原模型列表'}<button data-undo-model onClick={()=>patch(removed)}>撤销</button></div>}
        {editing?<div className="rp-add-model">
          <label>模型 ID<input data-model-id value={editing.id} onChange={e=>edit({...editing,id:e.target.value})}/></label>
          <label>模型别名<input data-model-name value={editing.display_name} placeholder="可选，默认使用模型 ID" onChange={e=>edit({...editing,display_name:e.target.value})}/></label>
          {editing.reasoning&&(()=>{
            const prof=effortProfile(id,s.protocol,editing.id)
            const res=resolveEffort(prof,editing.reasoning_effort)
            const warn=needsResponsesProtocol(s,editing)
            return <div className="rp-effort-edit">
              <span>思考强度</span>
              <div className="rp-effort-edit-col">
                <div className="rp-effort-segs" role="group" aria-label="思考强度">
                  {prof.stops.map(stop=>{
                    const pinned=editing.reasoning_effort===stop.value
                    const natural=!editing.reasoning_effort&&stop.value===prof.defaultValue
                    return <button type="button" key={stop.value} data-effort-stop={stop.value}
                      aria-pressed={pinned} data-natural-default={natural?'true':undefined}
                      onClick={()=>edit({...editing,reasoning_effort:stop.value})}>{stop.short}</button>
                  })}
                </div>
                <div className="rp-effort-edit-meta">
                  {editing.reasoning_effort?<>
                    <small>{res.legacyConflict?`原配置「${res.legacyConflict}」不适用当前协议`:`已固定（协议值 ${editing.reasoning_effort}）`}</small>
                    <button type="button" data-clear-effort onClick={()=>edit({...editing,reasoning_effort:undefined})}>清除指定</button>
                  </>:<small>当前未指定，点击档位可固定</small>}
                </div>
                {warn&&<small className="rp-effort-edit-warn">GPT-6.3 Astra 与 max 强度需将上方 API 协议切换为 OpenAI Responses</small>}
              </div>
            </div>
          })()}
          <div><label><input data-thinking type="checkbox" checked={editing.reasoning} onChange={e=>edit({
              ...editing,reasoning:e.target.checked,reasoning_effort:e.target.checked?editing.reasoning_effort:undefined
            })}/>推理/思考模型</label>
            <button onClick={()=>edit(undefined)}>取消</button>
            <button data-add-ok disabled={!editing.id.trim()} onClick={()=>{
              const model={...editing,id:editing.id.trim(),display_name:editing.display_name.trim()||editing.id.trim(),
                reasoning_effort:editing.reasoning?editing.reasoning_effort:undefined}
              if(s.models.some(m=>m.id===model.id)&&model.id!==original.current){fail('此模型已在列表中');return}
              const models=original.current?s.models.map(m=>m.id===original.current?model:m):[...s.models,model]
              patch({models,model:model.id});edit(undefined)
            }}>确定</button></div>
        </div>:choices&&fetched?<div className="rp-fetched">
          {choices.items.length>0&&<div className="rp-fetched-tools">
            <div className="rp-search-box">
              <Search size={14}/>
              <input data-model-filter type="search" autoFocus value={query}
                placeholder="搜索模型 ID（如 gpt、deepseek、claude、o3…）"
                onChange={e=>setQuery(e.target.value)}/>
            </div>
            <div className="rp-fetched-meta">
              <span>{fetched.visible.length===choices.items.length
                ?`共 ${choices.items.length} 个可添加模型`
                :`显示 ${fetched.visible.length} / ${choices.items.length} 个`}</span>
              {fetched.canHide&&<label className="rp-filter-toggle">
                <input data-hide-nonchat type="checkbox" checked={hideNonChat}
                  onChange={e=>setHideNonChat(e.target.checked)}/>
                隐藏 {fetched.nonChatCount} 个非对话模型
              </label>}
            </div>
          </div>}
          <div className="rp-fetched-list">{!choices.items.length
            ?<p className="rp-fetched-empty">{choices.total>0?`服务返回的 ${choices.total} 个模型均已在列表中`:'该服务未返回可用模型，请改用「手动添加」'}</p>
            :!fetched.visible.length
            ?<p className="rp-fetched-empty">未找到匹配「{query.trim()}」的模型</p>
            :fetched.visible.map(m=><label key={m}>
              <input type="checkbox" value={m} checked={checked.includes(m)}
                onChange={e=>mark(e.target.checked?[...checked,m]:checked.filter(v=>v!==m))}/>
              <span>{m}</span>
              {guessReasoning(m)&&<small className="rp-reasoning-tag">推理</small>}
            </label>)}</div>
          <div className="rp-fetched-actions">
            <button onClick={()=>{show(undefined);mark([]);setQuery('')}}>返回</button>
            <button data-pick className={checked.length?'primary':undefined} disabled={!checked.length}
              onClick={()=>add(checked.map(mid=>({id:mid,display_name:mid,reasoning:guessReasoning(mid)})))}>
              {s.model?`添加所选（${checked.length}）`:`添加并选用（${checked.length}）`}
            </button>
          </div>
        </div>:<div className="rp-model-actions">
          <button data-fetch className={!s.models.length?'rp-fetch-primary':undefined} disabled={invalid}
            title={changed?'先保存当前设置，再从 API 获取可用模型':'从当前 API 服务查询可用模型列表'} onClick={fetchList}>
            <Download/>{request.current?'正在获取…':'保存并获取模型'}</button>
          <button data-add-model onClick={()=>{original.current='';edit(blank)}}><Plus/>手动添加</button>
          {s.models.length>1&&<button className="danger" data-clear-models onClick={()=>{
            const prev={models:s.models,model:s.model}
            patch({models:[],model:''});undo(prev)
          }}>清空列表</button>}
        </div>}
        <details className="rp-advanced" key={id}><summary>高级设置</summary>
          <label>代理模式<select data-proxy value={s.proxy} onChange={e=>patch({proxy:e.target.value as Service['proxy'],proxy_address:''})}>
            <option value="system_auto">跟随系统设置</option><option value="explicit_https">指定 HTTPS 代理</option><option value="direct">直接连接</option>
          </select></label>
          {s.proxy==='explicit_https'&&<label>代理地址<input data-address placeholder="主机:端口" value={s.proxy_address} onChange={e=>patch({proxy_address:e.target.value})}/></label>}
        </details>
      </fieldset>
    </div>
    {error&&<p role="alert">{error}</p>}
    {leave?<div className="rp-actions" role="alert">
      <span>{editing||choices?'请返回完成模型编辑或放弃更改':'模型设置尚未保存'}</span>
      <button disabled={invalid} onClick={()=>void save(undefined,leave.proceed)}>保存并继续</button>
      <button autoFocus disabled={busy} onClick={()=>ask(undefined)}>继续编辑</button>
      <button data-discard disabled={busy} className="danger" onClick={()=>{clear();ask(undefined);leave.proceed()}}>放弃更改</button>
    </div>:<div className="rp-actions"><span>{editing?'请先完成上方模型编辑':choices?'勾选需要使用的模型后点击添加':deleting?'请先确认或取消删除':!s.models.length?'填写密钥后点击「保存并获取模型」从 API 拉取，或手动添加模型。':'密钥经当前 Windows 账户加密保存在本机，不会写入报告或传给求解进程。'}</span>
      <button onClick={cancel}>{request.current?'停止获取':'取消'}</button>
      <button className="primary" data-save-service disabled={invalid} onClick={()=>save()}><Check/>保存</button></div>}
  </>
}
