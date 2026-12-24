import {useEffect,useRef,useState} from 'react'
import {Check,Download,Eye,EyeOff,Plus,Settings2,X} from 'lucide-react'
import {invoke} from '@tauri-apps/api/core'
import {settings} from '../bridge'
import {addModels,builtin,credential,customService,type Model,type Service,type Settings as Data} from './state'

type Props={data:Data;update:(p:Data)=>void;close:()=>void}
const blank:Model={id:'',display_name:'',reasoning:false}
export function Settings({data,update,close}:Props){
  const modal=useRef<HTMLDialogElement>(null),secret=useRef<HTMLInputElement>(null)
  const rows=[...data.services].sort((a,b)=>Number(builtin(b.service.provider_id))-Number(builtin(a.service.provider_id)))
  const [s,set]=useState(()=>rows.find(p=>p.service.provider_id===data.active)!.service)
  const id=s.provider_id,custom=!builtin(id),saved=credential(s,data)
  const [reveal,expose]=useState(false),[busy,wait]=useState(false),[error,fail]=useState('')
  const [deleting,confirm]=useState(''),[editing,edit]=useState<Model>()
  const [choices,show]=useState<string[]>(),[checked,mark]=useState<string[]>([])
  const current=data.services.find(p=>p.service.provider_id===id)
  const oldKey=current?.credential_id
  const request=useRef(''),original=useRef('')
  function clear(){if(secret.current)secret.current.value='';expose(false)}
  function patch(fields:Partial<Service>){
    set({...s,...fields});fail('');confirm('')
    if(fields.base_url!==undefined){clear();show(undefined)}
  }
  function choose(value:Service){
    clear();set(value);edit(undefined);fail('');confirm('');show(undefined);mark([])
  }
  function cancel(){
    if(request.current)void invoke('report_abort',{requestId:request.current})
    if(!busy){clear();close()}
  }
  useEffect(()=>{
    const d=modal.current!,input=secret.current
    d.showModal()
    return ()=>{if(input)input.value='';d.close()}
  },[])
  async function customTab(){
    if(busy)return
    wait(true)
    try{choose(customService(await invoke<string>('report_settings',{action:{kind:'new_id'}})))}
    catch(e){fail(String(e))}finally{wait(false)}
  }
  async function save(remove?:string){
    if(busy)return
    wait(true);fail('')
    const action=remove&&remove!=='key'?{kind:'remove',provider_id:remove}:{kind:'save',service:s,delete_key:remove==='key'}
    const pending=settings(action,remove?undefined:secret.current?.value||undefined)
    clear()
    try{
      const next=await pending
      update(next)
      if(!remove){close();return}
      choose(next.services.find(p=>p.service.provider_id===next.active)!.service)
    }catch(e){fail(String(e))}finally{wait(false);confirm('')}
  }
  async function fetchList(){
    if(busy)return
    if(!saved?.mask||secret.current?.value||s.proxy!==saved.service.proxy||s.proxy_address!==saved.service.proxy_address){
      fail('请先保存服务地址、密钥和代理，再获取模型。');return
    }
    wait(true);fail('');mark([])
    request.current=crypto.randomUUID()
    try{
      const result=await invoke<string[]>('fetch_models',{providerId:id,requestId:request.current})
      show(result.filter(model=>!s.models.some(m=>m.id===model)))
    }catch(e){fail(String(e))}finally{request.current='';wait(false)}
  }
  function add(models:Model[]){
    patch(addModels(s,models));edit(undefined);show(undefined)
  }
  const invalid=busy||!!deleting||!!editing||!!choices||custom&&(!s.trusted||!s.display_name.trim()||!s.base_url)
  return <dialog className="rp-modal" ref={modal} aria-labelledby="settings-title" onCancel={e=>{e.preventDefault();cancel()}}>
    <div className="rp-modal-head"><Settings2/><h2 id="settings-title">模型与密钥</h2>
      <button aria-label="关闭" onClick={cancel}><X/></button></div>
    <div className="rp-scroll">
      <fieldset disabled={busy} className="rp-form">
        <div className="rp-providers" aria-label="提供商列表">{rows.map(p=>{
          const item=p.service,k=item.provider_id
          return <div key={k} className={id===k?'rp-picked':''}>
            <button data-provider={k} onClick={()=>choose(item)} title={item.display_name}>
              <strong>{item.display_name}</strong>{data.active===k&&<small>当前</small>}
              <span data-health-key={p.health}>{p.mask?'已配置':p.credential_id?'需更换':'未配置'}</span>编辑
            </button>
            {!builtin(k)&&(deleting===k?<><button onClick={()=>confirm('')}>取消</button>
              <button className="danger" data-confirm-provider onClick={()=>save(k)}>确认删除</button></>:
              <button className="danger" data-remove-provider={k} onClick={()=>confirm(k)}>删除</button>)}
          </div>
        })}</div>
        <div className="rp-tabs">
          <button aria-pressed={!custom} onClick={()=>choose(rows[0].service)}>内置提供商</button>
          <button aria-pressed={custom} data-provider="new" onClick={customTab}>自定义模型 API</button>
          {custom&&current&&<button onClick={customTab}><Plus/>新增服务</button>}
        </div>
        {custom?<>
          <label>显示名称<input data-display value={s.display_name} placeholder="例如：实验室模型" onChange={e=>patch({display_name:e.target.value})}/></label>
          <label>API 协议<select data-protocol value={s.protocol} onChange={e=>patch({protocol:e.target.value as Service['protocol']})}>
            <option value="openai_chat_completions">OpenAI Chat Completions</option><option value="openai_responses">OpenAI Responses</option></select></label>
          <label>API 地址<input data-base value={s.base_url} placeholder="https://…" onChange={e=>patch({base_url:e.target.value,trusted:false})}/></label>
          <label className="rp-trust"><input type="checkbox" checked={s.trusted} onChange={e=>patch({trusted:e.target.checked})}/>我信任此 HTTPS 地址，将为它单独录入密钥</label>
        </>:<label>提供商<select data-builtin value={id} onChange={e=>choose(rows.find(p=>p.service.provider_id===e.target.value)!.service)}>
          {rows.filter(p=>builtin(p.service.provider_id)).map(p=><option key={p.service.provider_id} value={p.service.provider_id}>{p.service.display_name}</option>)}
        </select></label>}
        <div className="rp-secret">
          <label>API 密钥<input ref={secret} data-secret type={reveal?'text':'password'} autoComplete="new-password" spellCheck={false}
            autoCapitalize="off" maxLength={2048} placeholder={saved?.mask?'留空保持不变':'输入 API 密钥'}/></label>
          <button aria-label={reveal?'隐藏密钥':'显示密钥'} onClick={()=>expose(!reveal)}>{reveal?<EyeOff/>:<Eye/>}</button>
        </div>
        {oldKey&&<div className="rp-key">{deleting==='key'?<>
          <span>将旧密文移入回收站？</span><button onClick={()=>confirm('')}>取消</button>
          <button className="danger" data-confirm-delete onClick={()=>save('key')}>确认删除</button></>:<>
          <span data-mask>{saved?.mask?'已加密保存 '+saved.mask:saved?'密钥不可用，请重新录入':'地址已更改，请单独录入密钥'}</span>
          <button className="danger" data-delete-key onClick={()=>confirm('key')}>删除密钥</button></>}</div>}
        <div className="rp-model-row">
          <label>当前模型<select data-model value={s.model} onChange={e=>patch({model:e.target.value})}>
            {!s.models.length&&<option value="">请添加模型</option>}
            {s.models.map(m=><option key={m.id} value={m.id}>{m.display_name}{m.reasoning?' · 推理':''}</option>)}
          </select></label>
          {s.model&&<button onClick={()=>{original.current=s.model;edit(s.models.find(m=>m.id===s.model))}}>编辑</button>}
          {s.model&&<button className="danger" onClick={()=>{
            const models=s.models.filter(m=>m.id!==s.model)
            patch({models,model:models[0]?.id??''});edit(undefined)
          }}>移除</button>}
        </div>
        {editing?<div className="rp-add-model">
          <label>模型 ID<input data-model-id value={editing.id} onChange={e=>edit({...editing,id:e.target.value})}/></label>
          <label>显示名称<input data-model-name value={editing.display_name} placeholder="可选，默认使用模型 ID" onChange={e=>edit({...editing,display_name:e.target.value})}/></label>
          <div><label><input data-thinking type="checkbox" checked={editing.reasoning} onChange={e=>edit({...editing,reasoning:e.target.checked})}/>推理/思考模型</label>
            <button onClick={()=>edit(undefined)}>取消</button>
            <button data-add-ok disabled={!editing.id.trim()} onClick={()=>{
              const model={...editing,id:editing.id.trim(),display_name:editing.display_name.trim()||editing.id.trim()}
              if(s.models.some(m=>m.id===model.id)&&model.id!==original.current){fail('此模型已在列表中');return}
              const models=original.current?s.models.map(m=>m.id===original.current?model:m):[...s.models,model]
              patch({models,model:model.id});edit(undefined)
            }}>确定</button></div>
        </div>:choices?<div className="rp-fetched">
          <div>{!choices.length?'没有可新增的模型':choices.map(m=><label key={m}><input type="checkbox" value={m} checked={checked.includes(m)}
            onChange={e=>mark(e.target.checked?[...checked,m]:checked.filter(v=>v!==m))}/>{m}</label>)}</div>
          <button onClick={()=>show(undefined)}>返回</button>
          <button data-pick disabled={!checked.length} onClick={()=>add(checked.map(id=>({id,display_name:id,reasoning:id==='deepseek-reasoner'})))}>添加所选（{checked.length}）</button>
        </div>:<div className="rp-model-actions">
          <button data-add-model onClick={()=>{original.current='';edit(blank)}}><Plus/>添加模型</button>
          <button data-fetch onClick={fetchList}><Download/>{request.current?'正在获取…':'获取可用模型'}</button>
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
    <div className="rp-actions"><span>密钥经当前 Windows 账户加密保存在本机，不会写入报告或传给求解进程。</span>
      <button onClick={cancel}>{request.current?'停止获取':'取消'}</button>
      <button className="primary" data-save-service disabled={invalid} onClick={()=>save()}><Check/>保存</button></div>
  </dialog>
}
