import {useEffect,useRef,useState} from 'react'
import {ArrowUp,KeyRound,LockKeyhole,Settings2,X,ShieldCheck,Check,FileText,PanelsTopLeft} from 'lucide-react'
import emblem from '../assets/sjtu-emblem.svg'
import {profiles,threadList,changeThread} from '../bridge'
import {ThreadList} from './ThreadList'
import {Welcome} from './Welcome'
import {configFor,credential,healthy,models,providers,selectedThread,threadAction,type Provider,type Config,type Profiles,type Thread,type Action} from './state'

type Props={generation?:number;offline:string;reconnect:()=>void;selected?:string;select:(id?:string)=>void;workbench:()=>void;activity:string}
type SettingsProps={data:Profiles;update:(p:Profiles)=>void;close:()=>void}
function Settings({data,update,close}:SettingsProps){
  const ref=useRef<HTMLDialogElement>(null)
  const [form,set]=useState(()=>configFor(data.active??'openai',data))
  const [busy,lock]=useState(false)
  const [message,note]=useState('')
  const [error,fail]=useState('')
  const [deleting,confirm]=useState(false)
  const {provider,base,model,proxy}=form
  const custom=provider==='custom'
  const key=credential(form,data)
  function patch(v:Partial<Config>){set({...form,...v});confirm(false);note('');fail('')}
  useEffect(()=>{const d=ref.current!;d.showModal();return ()=>d.close()},[])
  async function save(action:'record'|'save'|'remove'){
    if(busy)return
    lock(true);fail('');note('');confirm(false)
    try{
      const result=await profiles(action,form)
      if(!result)return
      update(result.profiles)
      set(configFor(provider,result.profiles))
      if(action==='save')close()
      else note(action==='record'?'密钥已加密保存在本机':'密钥已移入回收站')
    }catch(err){fail(String(err))}
    finally{lock(false)}
  }
  return <dialog ref={ref} className="rp-modal" aria-labelledby="settings-title" onCancel={e=>{e.preventDefault();if(!busy)close()}}>
    <div className="rp-modal-head"><Settings2/><h2 id="settings-title">模型与密钥</h2><button disabled={busy} onClick={close} aria-label="关闭"><X/></button></div>
    <fieldset disabled={busy} className="rp-form">
      <div className="rp-services">{(Object.keys(providers) as Provider[]).map(p=>
        <button key={p} data-provider={p} aria-pressed={provider===p} onClick={()=>patch(configFor(p,data))}>{providers[p]}</button>)}</div>
      <label>模型{custom?<input value={model} placeholder="输入模型名称" onChange={e=>patch({model:e.target.value})}/>:
        <select data-model value={model} onChange={e=>patch({model:e.target.value})}>{models[provider].map(v=><option key={v}>{v}</option>)}</select>}</label>
      <label>服务地址<input value={base} readOnly={!custom} placeholder="https://…" onChange={e=>patch({base:e.target.value,trusted:false})}/></label>
      {custom&&<label className="rp-trust"><input type="checkbox" checked={form.trusted} onChange={e=>patch({trusted:e.target.checked})}/>我信任此 HTTPS 地址，将为它单独录入密钥</label>}
      <label>代理模式<select data-proxy value={proxy} onChange={e=>patch({proxy:e.target.value as Config['proxy'],proxy_address:''})}>
        <option value="system_auto">跟随系统设置</option><option value="explicit_https">指定 HTTPS 连接代理</option><option value="direct">直接连接</option>
      </select></label>
      {proxy==='explicit_https'&&<label>代理地址<input placeholder="主机:端口" value={form.proxy_address} onChange={e=>patch({proxy_address:e.target.value})}/></label>}
      <div className="rp-key"><KeyRound/><b>API Key</b><span data-mask>{key?key.mask||'无法解密':'尚未录入'}</span>
        {key&&<button data-delete-key onClick={()=>confirm(true)}>删除</button>}
        <button className="rp-edit-key" data-record-key disabled={custom&&!form.trusted} onClick={()=>save('record')}>{key?'更换密钥':'录入密钥'}</button></div>
      {deleting&&<div className="rp-danger">将本机密文移入回收站？<button onClick={()=>confirm(false)}>取消</button><button data-confirm-delete onClick={()=>save('remove')}>确认删除</button></div>}
      <div className="rp-safe"><ShieldCheck/><span>密钥只在 Windows 原生窗口中录入，使用当前账户加密。<br/>录入即保存当前设置。3A 不连接模型服务。</span></div>
      {error&&<div role="alert">{error}</div>}
      {message&&<div role="status"><Check/>{message}</div>}
    </fieldset>
    <div className="rp-actions"><button disabled={busy} onClick={close}>关闭</button><button className="primary" disabled={busy||custom&&!form.trusted} onClick={()=>save('save')}>保存设置</button></div>
  </dialog>
}

export function Shell({generation,offline,reconnect,selected,select,workbench,activity}:Props){
  const [data,update]=useState<Profiles>({profiles:[],active:null})
  const [modal,show]=useState(false)
  const [items,list]=useState<Thread[]>([])
  const [error,fail]=useState('')
  const [settingsError,warn]=useState('')
  const [busy,lock]=useState(false)
  const ticket=useRef(0)
  const active=data.profiles.find(p=>p.config.provider===data.active)
  const current=selectedThread(items,selected)
  const settings=()=>show(true)
  useEffect(()=>{let live=true
    profiles('read').then(p=>{if(live&&p)update(p.profiles)}).catch(e=>{if(live)warn(String(e))})
    return ()=>{live=false}
  },[])
  async function act(kind:Action|'create'|'list',item?:Thread){
    const n=++ticket.current
    lock(true);fail('')
    try{
      let result:Thread|null|undefined
      if(kind==='create')result=await changeThread({kind})
      else if(kind!=='list'&&item)result=healthy(item)?await changeThread(threadAction(kind,item)):item
      const page=await threadList()
      if(n!==ticket.current)return
      list(page.items)
      const id=result?.id??selected
      select(selectedThread(page.items,id)?.id)
    }catch(e){if(n===ticket.current)fail(String(e))}
    finally{if(n===ticket.current)lock(false)}
  }
  useEffect(()=>{
    if(generation)void act('list')
    return ()=>{ticket.current++}
  },[generation])
  return <div className="report-shell" data-report>
    <div className="rp-top">
      <div className="rp-logo"><img alt="SJTU" src={emblem}/><b>TM1</b></div>
      <div className="rp-modes">
        <button aria-pressed="true" disabled><FileText/>报告模式</button>
        <button data-mode="workbench" onClick={workbench}><PanelsTopLeft/>工作台模式</button>
      </div>
      <div className="grow"/>
      {activity&&<button onClick={workbench} className="rp-activity">{activity} · 查看</button>}
      <button data-settings="header" onClick={settings}><i className={active?.mask?'configured':''}/>{active?.mask?providers[active.config.provider]:'未配置密钥'}<Settings2/></button>
    </div>
    <ThreadList items={items} busy={busy||!generation} id={current?.id} act={act}/>
    <div className="rp-body">
      {(settingsError||offline||error)&&<div className="rp-alert" role="alert">{settingsError||offline||error}
        {offline?<button onClick={reconnect}>重新连接</button>:error?<button onClick={()=>act('list')}>刷新报告</button>:null}</div>}
      <Welcome current={current} active={active} settings={settings} workbench={workbench}/>
      <div className="rp-composer">
        <div><textarea aria-label="报告输入" rows={1} disabled placeholder="描述工况，或提出你的换热问题…"/><button disabled aria-label="发送"><ArrowUp/></button></div>
        <small><LockKeyhole/>AI 对话求解将在 3B 开放，当前 3A 已启用双模式壳、线程管理与本机密钥库</small>
      </div>
    </div>
    {modal&&<Settings data={data} update={update} close={()=>show(false)}/>}
  </div>
}
