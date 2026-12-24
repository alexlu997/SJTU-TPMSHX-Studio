import {useEffect,useRef,useState} from 'react'
import {Settings2,X,Check} from 'lucide-react'
import type {Session,Template} from '../data'
import {TopBar} from '../TopBar'
import {Drawer} from '../Drawer'
import {profiles,threadList,changeThread} from '../bridge'
import {ThreadList} from './ThreadList'
import {Welcome} from './Welcome'
import {configFor,credential,healthy,models,providers,selectedThread,threadAction,type Provider,type Config,type Profiles,type Thread,type Action} from './state'

// Rapid mode switches can mount a second reader before the first native call ends.
let reading:ReturnType<typeof profiles>|undefined
function readProfiles(){
  return reading??=profiles('read').finally(()=>{reading=undefined})
}

type Props={
  session?:Session;offline:string;reconnect:()=>void;selected?:string;select:(id?:string)=>void
  narrow:boolean;workbench:()=>void;activity?:'running'|'paused';openCase?:(template?:Template)=>void
}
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
  const needsKey=!key?.mask
  const blocked=busy||custom&&!form.trusted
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
      <label>模型{custom?<input data-model value={model} placeholder="输入模型名称" onChange={e=>patch({model:e.target.value})}/>:
        <select data-model value={model} onChange={e=>patch({model:e.target.value})}>{models[provider].map(v=><option key={v}>{v}</option>)}</select>}</label>
      {custom&&<label>服务地址<input data-base value={base} placeholder="https://…" onChange={e=>patch({base:e.target.value,trusted:false})}/></label>}
      {custom&&<label className="rp-trust"><input type="checkbox" checked={form.trusted} onChange={e=>patch({trusted:e.target.checked})}/>我信任此 HTTPS 地址，将为它单独录入密钥</label>}
      <div className="rp-key">{deleting?
        <><span>将本机密文移入回收站？</span><button onClick={()=>confirm(false)}>取消</button>
          <button className="danger" data-confirm-delete onClick={()=>save('remove')}>确认删除</button></>:
        <><span>API Key</span><span data-mask>{key?key.mask||'无法解密':'尚未录入'}</span>
          {key&&<>{!needsKey&&<button data-record-key disabled={blocked} onClick={()=>save('record')}>更换</button>}
            <button className="danger" data-delete-key onClick={()=>confirm(true)}>删除</button></>}</>}
      </div>
      <label>代理模式<select data-proxy value={proxy} onChange={e=>patch({proxy:e.target.value as Config['proxy'],proxy_address:''})}>
        <option value="system_auto">跟随系统设置</option><option value="explicit_https">指定 HTTPS 连接代理</option><option value="direct">直接连接</option>
      </select></label>
      {proxy==='explicit_https'&&<label>代理地址<input data-address placeholder="主机:端口" value={form.proxy_address} onChange={e=>patch({proxy_address:e.target.value})}/></label>}
      <div className="rp-note">{error?<div role="alert">{error}</div>:message&&<div role="status"><Check/>{message}</div>}</div>
      <div className="rp-safe"><span>密钥仅在 Windows 原生窗口中录入，经当前账户加密后保存在本机。3A 不连接模型服务。</span></div>
    </fieldset>
    <div className="rp-actions"><button disabled={busy} onClick={close}>关闭</button>
      <button className="primary" disabled={blocked||deleting} data-record-key={needsKey?true:undefined}
        onClick={()=>save(needsKey?'record':'save')}>{needsKey?'录入密钥并保存':'保存'}</button></div>
  </dialog>
}

export function Shell({session,offline,reconnect,selected,select,workbench,activity,narrow,openCase}:Props){
  const generation=session?.generation
  const [drawer,showRail]=useState(false)
  useEffect(()=>{showRail(false)},[narrow])
  const [data,update]=useState<Profiles>({profiles:[],active:null})
  const [loading,setLoading]=useState(true)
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
    readProfiles().then(p=>{if(live&&p)update(p.profiles)}).catch(e=>{if(live)warn(String(e))})
      .finally(()=>{if(live)setLoading(false)})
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
      if(kind==='create'||kind==='open')showRail(false)
    }catch(e){if(n===ticket.current)fail(String(e))}
    finally{if(n===ticket.current)lock(false)}
  }
  useEffect(()=>{
    if(generation)void act('list')
    return ()=>{ticket.current++}
  },[generation])
  const rail=<ThreadList items={items} busy={busy||!generation} id={current?.id} act={act}
    close={narrow?()=>showRail(false):undefined}/>
  return <div className="report-shell" data-report aria-busy={busy||loading}>
    <TopBar mode="report" change={workbench} activity={activity}
      rail={narrow?{count:items.filter(t=>!t.hidden).length,open:()=>showRail(true)}:undefined}/>
    {!narrow?rail:drawer&&<Drawer side="left" label="我的报告" close={()=>showRail(false)}>{rail}</Drawer>}
    <div className="rp-body">
      {(settingsError||offline||error)&&<div className="rp-alert" role="alert">{offline||settingsError||error}
        {offline?<button onClick={reconnect}>重新连接</button>:error?<button onClick={()=>act('list')}>刷新报告</button>:null}</div>}
      <Welcome current={current} active={active} settings={loading?undefined:settings} cases={session?.cases??[]}
        openCase={session?openCase:undefined} busy={busy||!generation} create={()=>act('create')}/>
    </div>
    {modal&&<Settings data={data} update={update} close={()=>show(false)}/>}
  </div>
}
