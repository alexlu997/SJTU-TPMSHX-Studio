import {useState} from 'react'
import {Eye,EyeOff,FileText,FileWarning,FolderOpen,Plus,Trash2,ArrowLeft,HardDrive} from 'lucide-react'
import {healthText,healthy,visibleThreads,type Action,type Thread} from './state'

export function ThreadList({items,id,act,busy}:{items:Thread[];id?:string;act:(action:Action|'create',item?:Thread)=>void;busy:boolean}){
  const [hidden,setHidden]=useState(false)
  const [clear,setClear]=useState<string>()
  const shown=visibleThreads(items,hidden)
  function filter(value:boolean){setClear(undefined);setHidden(value)}
  return <div className="rp-rail" aria-label="本机报告" role="navigation">
    <button className="rp-new" data-create disabled={busy} onClick={()=>{filter(false);act('create')}}><Plus/>新建报告</button>
    <div className="rp-list-heading">{hidden?'已隐藏':'我的报告'}<span>{shown.length}</span></div>
    <div className="rp-threads">
      {!shown.length&&<div className="rp-empty"><FolderOpen/>{hidden?'没有隐藏的报告':'还没有报告'}<small>{hidden?'隐藏不会删除文件':'新建后会自动保存到本机'}</small></div>}
      {shown.map(t=><div key={t.id} data-thread={t.id} data-health={t.health} className={id===t.id?'rp-selected':''}>
        <button className="rp-select" aria-current={id===t.id} disabled={busy||hidden} onClick={()=>act('open',t)}>
          {healthy(t)?<FileText/>:<FileWarning/>}<strong>{t.title}</strong>
          <small>{healthy(t)?new Date(t.utc_ms).toLocaleString('zh-CN',{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}) + ' · 空白':healthText[t.health!]}</small>
        </button>
        {healthy(t)&&<button title={hidden?'恢复报告':'隐藏报告，不删除文件'} aria-label={hidden?'恢复报告':'隐藏报告'} data-visibility disabled={busy} onClick={()=>act('visibility',t)}>{hidden?<Eye/>:<EyeOff/>}</button>}
        {healthy(t)&&<button title="清空报告" aria-label="清空报告" data-clear disabled={busy} onClick={()=>setClear(t.id)}><Trash2/></button>}
        {clear===t.id&&<div className="rp-confirm">将这份报告移入 Windows 回收站？运行历史不变。
          <div><button onClick={()=>setClear(undefined)}>取消</button><button data-confirm-clear disabled={busy} onClick={()=>{setClear(undefined);act('clear',t)}}>确认清空</button></div>
        </div>}
      </div>)}
    </div>
    <button className="rp-filter" data-hidden onClick={()=>filter(!hidden)}>{hidden?<ArrowLeft/>:<EyeOff/>}{hidden?'返回我的报告':'已隐藏'}<span>{hidden?'':items.length-shown.length}</span></button>
    <div className="rp-local"><HardDrive/>报告明文保存在本机</div>
  </div>
}
