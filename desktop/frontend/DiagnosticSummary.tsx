import {useEffect,useState} from 'react'
import {Check,Copy} from 'lucide-react'
import {summarize} from './diagnostics'

export function Diagnostics({lines,ok,reasons}:{lines:string[];ok:boolean;reasons:string[]}){
  const {reason,advice}=summarize(lines,reasons)
  const [status,set]=useState('')
  useEffect(()=>{
    if(!status)return
    const id=setTimeout(()=>set(''),2300)
    return ()=>clearTimeout(id)
  },[status])
  async function copy(){
    try{
      await navigator.clipboard.writeText(lines.join('\n'))
      set('已复制')
    }catch{set('复制失败，请手动选择原文')}
  }
  if(ok&&!lines.length)return null
  return <div className="diagnostics">
    <div data-summary>
      <div>{reason}</div>
      {advice&&<div>建议　{advice}</div>}
    </div>
    {lines.length>0&&<details>
      <summary>查看原始诊断 ({lines.length})</summary>
      <button data-copy onClick={copy} aria-live="polite">{status==='已复制'?<Check/>:<Copy/>}{status||'复制原始诊断'}</button>
      <div className="raw-lines" tabIndex={0} aria-label="原始诊断">
        {lines.map((line,i)=><p key={i}>{line}</p>)}
      </div>
    </details>}
  </div>
}
