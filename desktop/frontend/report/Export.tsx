import {useEffect,useMemo,useRef,useState} from 'react'
import {Download,X} from 'lucide-react'
import {call} from '../bridge'
import type {Document} from './protocol'

type Preview={chapters:number;figures:number;bytes:number;limit:number;over_limit:boolean;status:string;missing:number;withheld:number}
const size=(n:number)=>n>=1048576?(n/1048576).toFixed(2)+' MiB':Math.ceil(n/1024)+' KiB'
const kinds:Record<string,string>={evidence:'核验事实',figure:'场图',user:'用户提问',assistant:'AI 解读',cancelled:'取消记录',error:'未完成记录',binding:'提交计算',proposal:'算例提案'}
const choices={
  include_prompts:'包含用户提问原文',
  include_ai_notes:'包含 AI 解读（标明未核验）',
  include_incomplete_appendix:'包含未完成或已取消记录附录',
}
export function Export({doc,disabled,reason}:{doc?:Document;disabled:boolean;reason?:string}){
  const [opened,open]=useState(false)
  return <>
    <button data-export-report className="rp-export" disabled={!doc||disabled} title={reason??'在本机另存为 HTML 或 Markdown'} onClick={()=>open(true)}>
      <Download/>导出报告</button>
    {opened&&doc&&<ExportDialog doc={doc} close={()=>open(false)}/>}
  </>
}
function ExportDialog({doc,close}:{doc:Document;close:()=>void}){
  const ref=useRef<HTMLDialogElement>(null)
  const [markdown,format]=useState(false),[embed,images]=useState(false)
  const [flags,setFlags]=useState({include_prompts:false,include_ai_notes:false,include_incomplete_appendix:false})
  const [end,until]=useState(doc.seq)
  const [reply,setReply]=useState<{key:object;preview?:Preview;issue?:string;done?:string}>()
  const [saving,lock]=useState(false)
  const request=useMemo(()=>({id:doc.id,hash:doc.hash,through_seq:end,format:markdown?'markdown':'html',embed_png:markdown&&embed,...flags}),
    [doc.id,doc.hash,end,markdown,embed,flags])
  const info=reply?.key===request?reply:undefined
  const p=info?.preview
  useEffect(()=>{
    const d=ref.current!
    d.showModal()
    return ()=>d.close()
  },[])
  useEffect(()=>{
    let active=true
    const timer=setTimeout(()=>call<Preview>('report_export_preview',{request}).then(
      preview=>{if(active)setReply({key:request,preview})},
      e=>{if(active)setReply({key:request,issue:String(e)})}),120)
    return ()=>{active=false;clearTimeout(timer)}
  },[request])
  async function save(){
    if(saving||!p||p.over_limit||!p.chapters)return
    lock(true)
    try{
      const out=await call<(Preview&{label:string})|null>('report_export',{request})
      setReply({key:request,preview:out??p,done:out?'已导出 '+out.label:'已取消保存'})
    }catch(e){setReply({key:request,preview:p,issue:String(e)})}
    finally{lock(false)}
  }
  return <dialog ref={ref} className="rp-modal export-dialog" aria-labelledby="export-title" onCancel={e=>{e.preventDefault();if(!saving)close()}}>
    <div className="rp-modal-head"><h2 id="export-title">导出报告</h2><button aria-label="关闭" disabled={saving} onClick={close}><X/></button></div>
    <div className="rp-scroll">
      <fieldset disabled={saving}>
        <legend>文件格式</legend>
        <label><input type="radio" name="format" value="html" checked={!markdown} onChange={()=>format(false)}/>HTML 印刷版（含图，可打印转 PDF）</label>
        <label><input type="radio" name="format" value="markdown" checked={markdown} onChange={()=>format(true)}/>Markdown 文本版</label>
        {markdown&&<div className="export-images">
          <label><input type="checkbox" name="embed_png" checked={embed} onChange={e=>images(e.target.checked)}/>嵌入 PNG（Base64）</label>
          <p>{embed?'部分阅读器不显示内嵌图片。打印请使用 HTML 印刷版。':'仅保留图注与 SHA-256 摘要。'}</p>
        </div>}
      </fieldset>
      <fieldset disabled={saving}>
        <legend>内容范围</legend>
        <label>导出至<select name="through_seq" value={end} onChange={e=>until(Number(e.target.value))}>
          <option value={doc.seq}>最新记录（{doc.seq}）</option>
          {doc.events.filter(e=>e.seq<doc.seq&&kinds[e.kind]).reverse().map(e=><option value={e.seq} key={e.seq}>记录 {e.seq} · {kinds[e.kind]}</option>)}
        </select></label>
        {(Object.keys(choices) as Array<keyof typeof choices>).map(k=><label key={k}>
          <input type="checkbox" name={k} checked={flags[k]} onChange={e=>setFlags({...flags,[k]:e.target.checked})}/>{choices[k]}</label>)}
      </fieldset>
      <div className="export-stats" role="status" aria-live="polite">
        {p?<><strong data-verified={p.status==='原件已复核'}>{p.status}</strong>
          <span>{p.chapters} 章 · {p.figures} 张图 · 约 {size(p.bytes)}</span>
          {p.missing>0&&<p>{p.missing} 张图缺失或损坏，仅保留图注与摘要。</p>}
          {(flags.include_prompts||flags.include_ai_notes)&&<p>分享前请核对所选原文中是否含有私人信息。</p>}
          {p.withheld>0&&<p>已省略 {p.withheld} 段可能含敏感信息的文字。</p>}
          {!p.chapters&&<p>暂无封存结果，请勾选对话或附录，或扩大记录范围。</p>}
          {p.over_limit&&<p>超过 {size(p.limit)} 上限，请缩小记录范围或改用纯文本 Markdown。</p>}
        </>:!info&&'正在复核原件和图件…'}
        {info?.done&&<p data-export-done>{info.done}</p>}
      </div>
      {info?.issue&&<div role="alert">{info.issue}</div>}
    </div>
    <div className="rp-actions">
      <button disabled={saving} onClick={close}>{info?.done?'完成':'取消'}</button>
      <button data-export-save className="primary" disabled={saving||!p?.chapters||p.over_limit} onClick={save}>{saving?'正在保存…':'另存为…'}</button>
    </div>
  </dialog>
}
