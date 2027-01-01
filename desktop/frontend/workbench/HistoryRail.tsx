import {summaryLabel} from '../calibration'
import {useEffect,useState} from 'react'
import {call} from '../bridge'
import {reference} from '../report/protocol'
import {Box, Cpu, Eye, EyeOff, History, X} from 'lucide-react'
import {fluidNames,heat} from '../data'
import {displayGate} from '../diagnostics'
import {qualification} from './history'
import type {Entry} from './historyState'
import type {HistoryState} from './useHistory'

type Props = {
  close?: () => void
  version?: string
  state:HistoryState
  selected?: string
  paused?:string
  busy: boolean
  readingBusy: boolean
  editing: boolean
  setup: () => void
  select: (item:Entry) => void
  toggle: (item:Entry) => void
  rebuild: () => void
}
const states:Record<string,string>={paused:'已暂停',failed:'计算失败',cancelled:'已取消',interrupted:'已中断',submitted:'已提交',running:'计算中'}

function Inlets({row}:{row:Entry}){
  if(!row.inlet_summary)return <small data-inlet="">工况未核实</small>
  const fmt=(v:number)=>String(+v.toPrecision(3)).length>6?v.toExponential(1):String(+v.toPrecision(3))
  return (['A','B'] as const).map(side=>{
    const r=row.inlet_summary![side],mass=r.control==='mass'
    const v=mass?r.mass_flow_kg_s!:r.u_mps,u=mass?'kg/s':'m/s'
    return <small key={side} data-inlet={side} title={side+' '+r.T_in_K+' K · '+v+' '+u+(mass?' · '+r.u_mps+' m/s':'')}>
      {side} {fmt(r.T_in_K)} K · {fmt(v)} {u}
    </small>
  })
}
function Summary({row}:{row:Entry}){
  const {eligibility:s,converged,Q}=row
  const {ok:good,notice}=displayGate(row.nu_only_applicability,converged,s.physical==='passed',
    s.applicability==='failed'?false:s.applicability==='passed'?true:null,s.design??'unverified')
  return <>
    <span className="run-title"><b>#{row.number}</b><strong>{row.label}</strong></span>
    <small>{row.topology} · {fluidNames[row.fluid_A]}–{fluidNames[row.fluid_B]}</small>
    <small>{row.dimension}D · {row.actual_shape?.join('×')}</small>
    <small data-testid="history-physics">{row.physics_label||'口径未核实'}{row.read_only&&' · 只读'}</small>
    {row.calibration_summary&&<small title={row.calibration_summary.evidence_sha256}>{summaryLabel(row.calibration_summary)}</small>}
    <Inlets row={row}/>
    {row.check_status==='verifying'?<span className="caution">待核验</span>:row.state==='completed'?<>
      <span className="quantity" data-q={Q.value} title={Q.value==null?undefined:Q.value+' '+Q.unit}>Q {heat(Q.value)} {Q.unit}</span>
      <span className="run-badges">
        <small className={converged?'ok':'caution'}>{converged==null?'未核实':converged?'已收敛':'未收敛'}</small>
        <small title={notice} className={good?'ok':'caution'}>{good?'资格通过':s.applicability==='failed'?'适用范围未通过':
          s.design==='eligible'?'未核实':qualification(s.design??'unverified')}</small>
      </span>
    </>:<span>{states[row.state]??'暂无结果'}</span>}
  </>
}

export function HistoryRail({version,state,selected,paused,busy,readingBusy,editing,setup,select,toggle,close,rebuild}:Props){
  const {list,loading,error,refresh,undo}=state
  const hidden=list.visibility==='hidden', disabled=busy||editing||!version
  const noRead=readingBusy||editing||!version
  const [pick,setPick]=useState<Entry[]>()
  const [notice,note]=useState('')
  const [saving,save]=useState(false)
  useEffect(()=>{setPick(undefined);note('')},[list.visibility,list.index_revision])
  async function download(){
    if(!pick||saving||pick.length<2)return
    save(true);note('')
    try{
      const out=await call<{label:string}|null>('export_metrics',{references:pick.map(reference)})
      if(out){note('已保存 '+out.label);setPick(undefined)}else note('已取消保存')
    }catch(e){note(String(e))}
    finally{save(false)}
  }
  const action=hidden?'取消隐藏':'隐藏'
  return <nav aria-label="算例导航">
    {close && <button className="close-history" aria-label="收起历史" onClick={close}><X/></button>}
    <button className="setup" aria-label="算例设置" aria-pressed={!selected} disabled={noRead} onClick={setup}>
      <Box/>算例
    </button>
    <h3><History/>{hidden?'已隐藏':'运行历史'} <small>{list.total}</small></h3>
    <button className="history-filter" disabled={noRead||loading}
      onClick={()=>refresh(hidden?'visible':'hidden')}>{hidden?<Eye/>:<EyeOff/>}{hidden?'返回运行历史':'显示已隐藏'} <small>{list.other}</small></button>
    {list.total>1&&<div className="history-export">
      {pick?<><button disabled={saving} onClick={()=>{setPick(undefined);note('')}}>取消</button>
        <button data-csv-save disabled={noRead||saving||pick.length<2} onClick={download}>导出 CSV ({pick.length})</button></>:
        <button data-csv-pick disabled={noRead||loading} onClick={()=>{setPick([]);note('')}}>对比导出 CSV</button>}
    </div>}
    {pick&&<small className="export-pick">{pick.length?'基准 #'+pick[0].number:'按顺序选 2–4 项，首项为基准'}</small>}
    {notice&&<small role="status">{notice}</small>}
    {undo && <div className="history-undo" role="status"><span>#{undo.number} {undo.hidden?'已隐藏':'已恢复'}</span>
      <button disabled={disabled} onClick={()=>toggle(undo)}>撤销</button></div>}
    <div className="history" aria-busy={loading}>
      {!!error && <div role="alert"><p>{error}</p><button disabled={noRead} onClick={()=>refresh(list.visibility)}>重试</button>
        {error.includes('history.corrupt') && <button disabled={disabled} onClick={rebuild}>重建历史索引</button>}</div>}
      {!error&&!list.items.length && <p>{loading?'正在读取…':hidden?'没有已隐藏的记录。':'计算完成后，可在这里切换结果。'}</p>}
      {list.items.map(row=>{
        const completed=row.state==='completed'
        return <div key={row.root_job_id} className="history-row" data-history-id={row.job_id} data-version={row.row_version}>
          <button data-job={completed?row.job_id:undefined} data-run={completed?row.number:undefined}
            aria-pressed={selected===row.job_id} disabled={noRead} onClick={()=>select(row)}
            title={`#${row.number} ${row.label} · ${row.topology} · ${row.actual_shape?.join('×')}`}>
            <Summary row={row}/>
          </button>
          {pick?completed&&<input className="pick-run" type="checkbox" aria-label={'对比 #'+row.number}
            checked={pick.includes(row)} disabled={noRead||saving||!pick.includes(row)&&pick.length>=4}
            onChange={e=>setPick(e.target.checked?[...pick,row]:pick.filter(x=>x!==row))}/>:
          <button className="visibility"  disabled={disabled||paused===row.job_id} aria-label={action+' #'+row.number}
            title={action+' · 不删除结果文件'} onClick={()=>toggle(row)}>{hidden?<Eye/>:<EyeOff/>}</button>}
        </div>
      })}
      {list.next_cursor&&<button className="more" disabled={noRead||loading} onClick={()=>refresh(list.visibility,true)}>加载更多</button>}
    </div>
    <small>{editing?'应用或取消编辑后可切换历史':busy?'任务进行中，可查看历史结果':'历史保存在本机。恢复暂停任务需要相同构建。'}</small>
    <strong className={version?'green':'warn'}><Cpu/>{version?`本机已连接 · v${version}`:'本机未连接'}</strong>
  </nav>
}
