import {useLayoutEffect,useRef,useState} from 'react'
import {Eye,EyeOff,Ellipsis,FileText,FileWarning,FolderOpen,Plus,Settings2,Trash2,ArrowLeft,HardDrive,X} from 'lucide-react'
import {healthText,healthy,menuPosition,visibleThreads,type Action,type Thread} from './state'

type Props={status:Map<string,string>;homeDraft:boolean;items:Thread[];id?:string;busy:boolean;browse?:boolean;memoryActive?:boolean;openSettings?:()=>void;act:(action:Action|'create'|'home',item?:Thread)=>void;close?:()=>void}

function More({item,act,busy}:Pick<Props,'act'|'busy'>&{item:Thread}){
  const [open,toggle]=useState(false)
  const [confirm,ask]=useState(false)
  const trigger=useRef<HTMLButtonElement>(null)
  const panel=useRef<HTMLDivElement>(null)
  useLayoutEffect(()=>{
    if(!open)return
    const el=panel.current!,button=trigger.current!
    const align=()=>{
      const {top,left}=menuPosition(button.getBoundingClientRect(),el.getBoundingClientRect(),{width:innerWidth,height:innerHeight})
      el.style.top=top+'px'
      el.style.left=left+'px'
    }
    align()
    const focus=el.querySelector<HTMLElement>('[data-cancel],button')??el
    focus.focus({preventScroll:true})
    function outside(e:Event){
      if(!el.contains(e.target as Node)&&!button.contains(e.target as Node))toggle(false)
    }
    function escape(e:KeyboardEvent){
      if(e.key!=='Escape')return
      e.preventDefault()
      e.stopPropagation()
      toggle(false)
      button.focus({preventScroll:true})
    }
    const scroll=()=>toggle(false)
    window.addEventListener('pointerdown',outside,true)
    window.addEventListener('focusin',outside,true)
    window.addEventListener('keydown',escape,true)
    window.addEventListener('resize',align)
    window.addEventListener('scroll',scroll,true)
    return ()=>{
      window.removeEventListener('pointerdown',outside,true)
      window.removeEventListener('focusin',outside,true)
      window.removeEventListener('keydown',escape,true)
      window.removeEventListener('resize',align)
      window.removeEventListener('scroll',scroll,true)
    }
  },[open,confirm])
  function run(action:Action){
    toggle(false)
    act(action,item)
  }
  return <>
    <button className="rp-more" disabled={busy} aria-label="更多操作" aria-expanded={open}
      ref={trigger} onClick={()=>{ask(false);toggle(!open)}}><Ellipsis/></button>
    {open&&<div ref={panel} className="rp-menu" role="group" aria-label="报告操作" tabIndex={-1}>
      {!healthy(item)?<p>日志只读，原文件已保留。</p>:confirm?<>
        <p>移入回收站？运行历史不变。</p>
        <button data-cancel onClick={()=>ask(false)}>取消</button>
        <button className="danger" data-confirm-clear onClick={()=>run('clear')}><Trash2/>移入回收站</button>
      </>:<>
        <button data-visibility onClick={()=>run('visibility')}>{item.hidden?<><Eye/>恢复</>:<><EyeOff/>隐藏</>}</button>
        <button className="danger" data-clear onClick={()=>ask(true)}><Trash2/>移入回收站</button>
      </>}
      <small>编号 {item.id.slice(0,8)}</small>
    </div>}
  </>
}

export function ThreadList({status,browse,homeDraft,items,id,act,busy,memoryActive,openSettings,close}:Props){
  const [hidden,setHidden]=useState(false)
  const shown=visibleThreads(items,hidden)
  return <div className="rp-rail" aria-label="本机报告" role="navigation">
    <div className="rp-new-row">
      <button className="rp-new" data-create disabled={busy} onClick={()=>{setHidden(false);act('create')}}><Plus/>新建报告</button>
      {close&&<button aria-label="收起报告栏" onClick={close}><X/></button>}
    </div>
    {homeDraft&&<button data-home-draft disabled={busy} onClick={()=>act('home')}>返回首页草稿</button>}
    <div className="rp-list-heading">{hidden?'已隐藏':'我的报告'}<span>{shown.length}</span></div>
    <div className="rp-threads">
      {!shown.length&&<div className="rp-empty"><FolderOpen/>{hidden?'没有隐藏的报告':'还没有报告'}<small>{hidden?'隐藏不会删除文件':'新建后自动保存在本机'}</small></div>}
      {shown.map(t=><div key={t.id} data-thread={t.id} data-health={t.health} className={id===t.id?'rp-selected':''}>
        <button className="rp-select" aria-current={id===t.id} disabled={busy&&!browse||hidden} onClick={()=>act('open',t)}>
          {healthy(t)?<FileText/>:<FileWarning/>}<strong title={t.status==='active'?t.title:undefined}>{t.status==='active'?t.title:'未命名报告'}</strong>
          <small title={new Date(t.utc_ms).toLocaleString("zh-CN")}>{healthy(t)?new Date(t.utc_ms).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'})+' · '+(status.get(t.id)??(t.status==='active'?'已记录':'空白')):healthText[t.health!]}</small>
        </button>
        <More item={t} act={act} busy={busy}/>
      </div>)}
    </div>
    <button className="rp-filter" data-hidden onClick={()=>setHidden(!hidden)}>{hidden?<ArrowLeft/>:<EyeOff/>}{hidden?'返回我的报告':'已隐藏'}<small>{hidden?'':items.length-shown.length}</small></button>
    {openSettings&&<button type="button" className="rp-filter rp-rail-settings" data-open-settings title="设置 · Ctrl+," aria-keyshortcuts="Control+," onClick={openSettings}>
      <Settings2/>设置{memoryActive?<small className="rp-pref-on">偏好已启</small>:null}
    </button>}
    <div className="rp-local"><HardDrive/>报告明文保存在本机</div>
  </div>
}
