import type {ReactNode} from 'react'
import {FileText,History,LoaderCircle,PanelsTopLeft} from 'lucide-react'
import emblem from './assets/sjtu-emblem.svg'
import type {AppMode} from './data'

type Props = {
  mode:AppMode
  change:()=>void
  rail?:{count:number;open:()=>void}
  activity?:'running'|'paused'|'reading'
  children?:ReactNode
}

export function TopBar({mode,change,rail,activity,children}:Props){
  const report=mode==='report'
  const hint=activity==='paused'?'计算已暂停，返回工作台':activity==='running'?'正在计算，返回工作台':activity==='reading'?'正在读取':'工作台'
  return <header className="app-bar">
    <div className="app-identity">
      {rail&&<button className="history-trigger" aria-haspopup="dialog" onClick={rail.open}
        aria-label={report?'打开报告列表（'+rail.count+' 条）':'算例和运行历史，'+rail.count+' 条'}>
        {report?<FileText/>:<History/>}{report?'列表':'历史'}<small>{rail.count}</small>
      </button>}
      <img className="brand" src={emblem} alt="SJTU"/><b>SJTU-TPMSHX</b>
    </div>
    <div className="mode-switch" role="group" aria-label="工作模式">
      <button data-mode="report" aria-pressed={report} onClick={()=>{if(!report)change()}}><FileText/>报告</button>
      <button data-mode="workbench" aria-pressed={!report} onClick={()=>{if(report)change()}} title={hint}>
        <PanelsTopLeft/>工作台
        {report&&activity&&<span className="activity" data-activity={activity} aria-label={hint}>
          {activity==='running'?<LoaderCircle/>:null}
        </span>}
      </button>
    </div>
    {children}
  </header>
}
