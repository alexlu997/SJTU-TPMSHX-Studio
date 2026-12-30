import {FactCalibration} from './FactLink'
import {useEffect,useMemo,useRef,useState} from 'react'
import {validationQueue} from '../workbench/validation'
import {Download,X} from 'lucide-react'
import {call,connection} from '../bridge'
import {chartTitle,defaults,type Preferences} from './SweepCharts'
import {checkView,evidenceIndex,project,sweepKey,type ChartSelection,type Document,type SweepView} from './protocol'

type Preview={chapters:number;figures:number;charts:number;bytes:number;limit:number;over_limit:boolean;status:string;missing:number;withheld:number}
const size=(n:number)=>n>=1048576?(n/1048576).toFixed(2)+' MiB':Math.ceil(n/1024)+' KiB'
const kinds:Record<string,string>={study_evidence:'研究候选',qc_evidence:'几何核查',study_proposal:'研究提案',study_approved:'研究批准',study_binding:'研究回执',compaction_v2:'上下文整理',sweep:'参数扫描',approved:'批准工况',evidence:'核验事实',figure:'场图',user:'用户提问',assistant:'AI 解读',cancelled:'取消记录',error:'未完成记录',binding:'提交计算',proposal:'算例提案'}
const choices={
  include_prompts:'包含用户提问原文',
  include_ai_notes:'包含 AI 解读（标明未核验）',
  include_incomplete_appendix:'包含未完成或已取消记录附录',
}
export function Export({doc,disabled,reason,preferences}:{preferences:Preferences;doc?:Document;disabled:boolean;reason?:string}){
  const [opened,open]=useState(false)
  return <>
    <button data-export-report className="rp-export" disabled={!doc||disabled} title={reason??'在本机另存为 HTML 或 Markdown'} onClick={()=>open(true)}>
      <Download/>导出报告</button>
    {opened&&doc&&<ExportDialog key={doc.hash} doc={doc} preferences={preferences} close={()=>open(false)}/>}
  </>
}
function ExportDialog({doc,close,preferences}:{preferences:Preferences;doc:Document;close:()=>void}){
  const ref=useRef<HTMLDialogElement>(null)
  const [markdown,format]=useState(false),[embed,images]=useState(false)
  const [flags,setFlags]=useState({include_prompts:false,include_ai_notes:false,include_incomplete_appendix:false})
  const [end,until]=useState(doc.seq)
  const runs=useMemo(()=>[...new Map(evidenceIndex(project(doc.events.filter(e=>e.seq<=end))).sets
    .flatMap(s=>s.runs).map(r=>[r.result_sha256,r])).values()],[doc,end])
  const [reply,setReply]=useState<{key:object;preview?:Preview;issue?:string;done?:string}>()
  const [saving,lock]=useState(false)
  const [stage,phase]=useState('正在核验原件…')
  const [queue]=useState(()=>validationQueue(120))
  const seq=useRef(0)
  const [projection,setProjection]=useState<{end:number;views:SweepView[];charts:ChartSelection[];error?:string}>()
  const [attempt,retry]=useState(0)
  const prefix=projection?.end===end?projection:undefined
  useEffect(()=>{
    const ticket=++seq.current
    const generation=connection()
    const live=()=>ticket===seq.current&&generation===connection()
    async function read(){
      const index=evidenceIndex(project(doc.events.filter(e=>e.seq<=end)))
      const views:SweepView[]=[],charts:ChartSelection[]=[]
      let i=0
      for(const {data,approved} of index.sweeps.values()){
        if(!live())return
        phase('正在核验扫描原件 '+(++i)+'/'+index.sweeps.size)
        const key=sweepKey(doc,data,end)
        const view=checkView(await call<SweepView>('report_sweep_data',{request:{key}},generation),key,generation,data,approved!,index.sets)
        if(!live())return
        phase('正在准备图表…')
        if(!view.plots.some(p=>p.available))continue
        views.push(view)
        for(const {choice} of defaults(view,preferences)){
          charts.push({sweep_id:key.sweep_id,sweep_hash:key.sweep_hash,choice,view_digest:view.view_digest})
        }
      }
      if(live())setProjection({end,views,charts})
    }
    phase('正在核验原件…')
    const cancel=queue.schedule(()=>read().catch(e=>{if(live())setProjection({end,views:[],charts:[],error:String(e)})}))
    return ()=>{seq.current++;cancel()}
  },[doc,end,attempt,preferences])
  function refresh(){
    setProjection(undefined)
    retry(n=>n+1)
  }
  const request=useMemo(()=>prefix&&!prefix.error?{id:doc.id,hash:doc.hash,through_seq:end,
    format:markdown?'markdown':'html',embed_png:markdown&&embed,...flags,charts:prefix.charts}:undefined,
    [doc.id,doc.hash,end,markdown,embed,flags,prefix])
  const info=reply?.key===request?reply:undefined
  const p=info?.preview
  useEffect(()=>{
    const d=ref.current!
    d.showModal()
    return ()=>d.close()
  },[])
  useEffect(()=>{
    if(!request)return
    const ticket=++seq.current
    phase('正在准备图表与导出预览…')
    const cancel=queue.schedule(async()=>{
      try{
        const preview=await call<Preview>('report_export_preview',{request})
        if(ticket===seq.current)setReply({key:request,preview})
      }catch(e){if(ticket===seq.current)setReply({key:request,issue:String(e)})}
    })
    return ()=>{seq.current++;cancel()}
  },[request])
  async function save(){
    if(!request||saving||!p||p.over_limit||!p.chapters)return
    const ticket=++seq.current
    lock(true)
    setReply({key:request,preview:p})
    try{
      const out=await call<(Preview&{label:string})|null>('report_export',{request})
      if(seq.current===ticket)setReply({key:request,preview:out??p,done:out?'已导出 '+out.label:'已取消保存'})
    }catch(e){if(seq.current===ticket)setReply({key:request,preview:p,issue:String(e)})}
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
          <p>{embed?'部分阅读器不显示内嵌图片。打印请使用 HTML 印刷版。':'保留数据表、图注与 SHA-256 摘要。'}</p>
        </div>}
      </fieldset>
      <fieldset disabled={saving}>
        <legend>内容范围</legend>
        <label>导出至<select name="through_seq" value={end} onChange={e=>{setProjection(undefined);until(Number(e.target.value))}}>
          <option value={doc.seq}>最新记录（{doc.seq}）</option>
          {doc.events.filter(e=>e.seq<doc.seq&&kinds[e.kind]).reverse().map(e=><option value={e.seq} key={e.seq}>记录 {e.seq} · {kinds[e.kind]}</option>)}
        </select></label>
        {(Object.keys(choices) as Array<keyof typeof choices>).map(k=><label key={k}>
          <input type="checkbox" name={k} checked={flags[k]} onChange={e=>setFlags({...flags,[k]:e.target.checked})}/>{choices[k]}</label>)}
      </fieldset>
      {!!runs.length&&<details><summary>封存执行依据（{runs.length}）· 随核验事实导出，独立于 AI 解读</summary>
        {runs.map(r=><div key={r.result_sha256}>#{r.number}<FactCalibration run={r}/></div>)}</details>}
      {!!prefix?.views.length&&<fieldset disabled={saving} data-export-charts>
        <legend>包含扫描图表</legend>
        {prefix.views.map(view=>{
          const {sweep_id,sweep_hash}=view.key
          return <div key={sweep_id}>
            <p>扫描 · {view.points.flatMap(p=>p.sample?['#'+p.sample.number]:[]).join('、')}</p>
            {view.plots.filter(p=>p.available).map(({choice})=>{
              const selected=prefix.charts.find(c=>c.sweep_id===sweep_id&&c.choice===choice)
              return <label key={chartTitle(choice)}>
                <input type="checkbox" name="charts" checked={!!selected} onChange={()=>{
                  const charts=selected?prefix.charts.filter(c=>c!==selected):
                    [...prefix.charts,{sweep_id,sweep_hash,choice,view_digest:view.view_digest}]
                  setProjection({...prefix,charts})
                }}/>{chartTitle(choice)}
              </label>
            })}
          </div>
        })}
      </fieldset>}
      {prefix?.error&&<div role="alert">{prefix.error}
        <button onClick={refresh}>重新核验</button></div>}
      <div className="export-stats" role="status" aria-live="polite">
        {p?<><strong data-verified={p.status==='原件已复核'}>{p.status}</strong>
          <span>{p.chapters} 章 · {p.figures} 张场图{p.charts>0&&` · ${p.charts} 张扫描图`} · 约 {size(p.bytes)}</span>
          {p.missing>0&&<p>{p.missing} 张图缺失或损坏，仅保留图注与摘要。</p>}
          {(flags.include_prompts||flags.include_ai_notes)&&<p>分享前请核对所选原文中是否含有私人信息。</p>}
          {p.withheld>0&&<p>已省略 {p.withheld} 段可能含敏感信息的文字。</p>}
          {!p.chapters&&<p>暂无封存结果，请勾选对话或附录，或扩大记录范围。</p>}
          {p.over_limit&&<p>超过 {size(p.limit)} 上限，请缩小记录范围或改用纯文本 Markdown。</p>}
        </>:!info&&!prefix?.error&&stage}
      </div>
    </div>
    <div className="rp-actions">
      {saving?<span role="status">等待选择位置，确认后核验原件并写入文件…</span>:
        info?.issue?<span role="alert">{info.issue} <button onClick={refresh}>重新核验</button></span>:
        info?.done&&<span role="status" data-export-done>{info.done}</span>}
      <button disabled={saving} onClick={close}>{info?.done?'完成':'取消'}</button>
      <button data-export-save className="primary" disabled={saving||!p?.chapters||p.over_limit} onClick={save}>{saving?'选择位置与写入…':'另存为…'}</button>
    </div>
  </dialog>
}
