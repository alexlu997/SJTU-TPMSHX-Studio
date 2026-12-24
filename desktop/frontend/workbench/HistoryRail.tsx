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
  editing: boolean
  setup: () => void
  select: (item:Entry) => void
  toggle: (item:Entry) => void
  rebuild: () => void
}
const states:Record<string,string>={paused:'已暂停',failed:'计算失败',cancelled:'已取消',interrupted:'已中断',submitted:'已提交',running:'计算中'}

function Summary({row}:{row:Entry}){
  const {eligibility:s,converged,Q}=row
  const {ok:good,notice}=displayGate(row.nu_only_applicability,converged,s.physical==='passed',
    s.applicability==='failed'?false:s.applicability==='passed'?true:null,s.design)
  return <>
    <span className="run-title"><b>#{row.number}</b><strong>{row.label}</strong></span>
    <small>{row.topology} · {fluidNames[row.fluid_A]}–{fluidNames[row.fluid_B]}</small>
    <small>{row.dimension}D · {row.actual_shape?.join('×')}</small>
    {row.state==='completed'?<>
      <span className="quantity" data-q={Q.value} title={Q.value==null?undefined:Q.value+' '+Q.unit}>Q {heat(Q.value)} {Q.unit}</span>
      <span className="run-badges">
        <small className={converged?'ok':'caution'}>{converged==null?'未核实':converged?'已收敛':'未收敛'}</small>
        <small title={notice} className={good?'ok':'caution'}>{good?'资格通过':s.applicability==='failed'?'适用范围未通过':
          s.design==='eligible'?'未核实':qualification(s.design)}</small>
      </span>
    </>:<span>{states[row.state]??'暂无结果'}</span>}
  </>
}

export function HistoryRail({version,state,selected,paused,busy,editing,setup,select,toggle,close,rebuild}:Props){
  const {list,loading,error,refresh,undo}=state
  const hidden=list.visibility==='hidden', disabled=busy||editing||!version
  const action=hidden?'取消隐藏':'隐藏'
  return <nav aria-label="算例导航">
    {close && <button className="close-history" aria-label="收起历史" onClick={close}><X/></button>}
    <button className="setup" aria-label="算例设置" aria-pressed={!selected} disabled={disabled} onClick={setup}>
      <Box/>算例
    </button>
    <h3><History/>{hidden?'已隐藏':'运行历史'} <small>{list.total}</small></h3>
    <button className="history-filter" disabled={disabled||loading}
      onClick={()=>refresh(hidden?'visible':'hidden')}>{hidden?<Eye/>:<EyeOff/>}{hidden?'返回运行历史':'显示已隐藏'} <small>{list.other}</small></button>
    {undo && <div className="history-undo" role="status"><span>#{undo.number} {undo.hidden?'已隐藏':'已恢复'}</span>
      <button disabled={disabled} onClick={()=>toggle(undo)}>撤销</button></div>}
    <div className="history" aria-busy={loading}>
      {!!error && <div role="alert"><p>{error}</p><button disabled={disabled} onClick={()=>refresh(list.visibility)}>重试</button>
        {error.includes('history.corrupt') && <button disabled={disabled} onClick={rebuild}>重建历史索引</button>}</div>}
      {!error&&!list.items.length && <p>{loading?'正在读取…':hidden?'没有已隐藏的记录。':'计算完成后，可在这里切换结果。'}</p>}
      {list.items.map(row=>{
        const completed=row.state==='completed'
        return <div key={row.root_job_id} className="history-row" data-history-id={row.job_id} data-version={row.row_version}>
          <button data-job={completed?row.job_id:undefined} data-run={completed?row.number:undefined}
            aria-pressed={selected===row.job_id} disabled={disabled} onClick={()=>select(row)}
            title={`#${row.number} ${row.label} · ${row.topology} · ${row.actual_shape?.join('×')}`}>
            <Summary row={row}/>
          </button>
          <button className="visibility" disabled={disabled||paused===row.job_id} aria-label={action+' #'+row.number}
            title={action+' · 不删除结果文件'} onClick={()=>toggle(row)}>{hidden?<Eye/>:<EyeOff/>}</button>
        </div>
      })}
      {list.next_cursor&&<button className="more" disabled={disabled||loading} onClick={()=>refresh(list.visibility,true)}>加载更多</button>}
    </div>
    <small>{editing?'应用或取消编辑后可切换历史':busy?'任务处理中，暂不可切换':'历史保存在本机。恢复暂停任务需要相同构建。'}</small>
    <strong className={version?'green':'warn'}><Cpu/>{version?`本机已连接 · v${version}`:'本机未连接'}</strong>
  </nav>
}
