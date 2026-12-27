import {ChevronDown,Info, RotateCcw, SlidersHorizontal, ArrowRightLeft, Box, Droplets} from 'lucide-react'
import type {Controller} from './useEditor'
import {fluidNames,pressure, type Case} from '../data'

export type Form = Record<string, string>
const inputs = [
  ['cell', '胞元尺寸', 'mm'], ['wall', '壁厚', 'mm'],
  ['ta', 'A 侧入口温度', 'K'], ['ua', 'A 侧入口速度', 'm/s'],
  ['tb', 'B 侧入口温度', 'K'], ['ub', 'B 侧入口速度', 'm/s'],
]

export function compact(raw:string, unit:string) {
  const n = Number(raw)
  if (!raw || !Number.isFinite(n)) return raw
  return String(+(unit === 'K' && n >= 100 ? n.toFixed(2) : n.toPrecision(4)))
}

type Props = {
  edit?:Controller['open']
  c: Case
  file: boolean
  historyNumber?:number
  manual: boolean
  recommend: () => void
  refine?:()=>void
  fine?:boolean
  warnings: {message:string}[]
  form: Form
  locked: boolean
  paused: boolean
  reset: () => void
  change: (key: string, value: string) => void
}

export function SetupInspector({edit, c, file, historyNumber, manual, recommend, refine, fine, warnings, form, locked, paused, reset, change}: Props) {
  const three = c.solver.Nz > 1
  function fluid(side: 'A' | 'B') {
    const inlet = side === 'A' ? c.fluid_A : c.fluid_B
    return <>
      <h3 className="split"><button className="fluid-link" data-edit={'fluid-'+side}
        title={'编辑流体 '+side} disabled={locked||!edit} onClick={()=>edit?.({group:'fluid',side},'fluid-'+side)}>
        <span className={side.toLowerCase()}>{side} 侧 · {fluidNames[inlet.type]}</span><ChevronDown/></button></h3>
      <div className="row"><span>入口压力</span><strong title={inlet.P_in_Pa+' Pa'}>{pressure(inlet.P_in_Pa)}</strong></div>
    </>
  }
  return <>
    <section>
      <h3>网格数量<button disabled={locked} onClick={reset}><RotateCcw/>{historyNumber?'还原历史参数':file ? '还原文件' : '恢复模板'}</button></h3>
      <div className="counts">{['Nx','Ny','Nz'].map((axis,i) => {
        const key = axis.toLowerCase()
        return <label key={axis}>{axis}
          <input type="number" min={i === 2 && three ? 2 : 1} step="1"
            disabled={locked || i === 2 && !three} value={form[key]}
            onChange={e => change(key, e.target.value)}/>
        </label>
      })}</div>
      <div className="row grid-mode" data-grid-mode={manual?'manual':'auto'}>
        <span>{historyNumber && '来自历史 #'+historyNumber+' · '}{manual ? historyNumber?'原网格锁定':file?'文件锁定':'手动锁定' : '自动推荐'}{fine&&' · 500,000 格'}</span>
        {refine&&!locked&&!fine&&<button data-grid-tier="shanghai-500k" title="200 × 50 × 50，仅更改网格" onClick={refine}>精细 50 万</button>}
        <button disabled={locked} onClick={recommend}>重算推荐</button>
      </div>
    </section>
    <section>
      <h3>结构参数</h3>
      <div className="row"><span>拓扑类型</span><div className="seg">
        {['Gyroid','Diamond'].map(tpms => <button key={tpms} disabled={locked}
          aria-pressed={form.tpms === tpms} onClick={() => change('tpms', tpms)}>{tpms}</button>)}
      </div></div>
      <p>等值面偏置 δ · {c.geometry.delta_levelset}（在外域中编辑）</p>
      {c.zones.enabled===true?<details className="archive-parameters"><summary>连续控制场 · 只读</summary>
        <pre>{JSON.stringify(c.zones.config,null,2)}</pre></details>:<p>均匀胞元与壁厚</p>}
      {inputs.map(([k,name,symbol],i) => {
        if(i<2&&c.zones.enabled)return null
        const mass = k==='ua' && c.fluid_A.mass_flow_kg_s!==null || k==='ub' && c.fluid_B.mass_flow_kg_s!==null
        const label = mass ? name.replace('速度','质量流量') : name, unit = mass ? 'kg/s' : symbol
        return <div key={k}>
        {i === 2 && fluid('A')}{i === 4 && fluid('B')}
        <label className="row"><span>{label.replace(/^[AB] 侧/,'')}</span><div className="number">
          <input aria-label={label} type="number" min="0" step="any" disabled={locked} value={form[k]}
            title={`完整值 ${form[k]} ${unit}`} onChange={e => change(k, e.target.value)}/>
          <span aria-hidden="true">{compact(form[k], unit)}</span>{unit}
        </div></label>
      </div>})}
    </section>
    <div className="edit-links">
      {([['domain','外域','外域与导热',Box],['fluid','流体','工质与入口',Droplets],
        ['ports','端口','端口设置',ArrowRightLeft],['solver','求解','求解设置',SlidersHorizontal]] as const)
        .map(([group,name,title,Icon])=>{
          const key=group==='fluid'?'fluid-A':group
          return <button key={group} data-edit={group==='fluid'?'fluids':key} aria-label={title} title={title} disabled={locked||!edit}
            onClick={()=>edit?.({group,side:'A'},group==='fluid'?'fluids':key)}><Icon/>{name}</button>
        })}
    </div>
    {warnings.length>0 && <details className="preflight"><summary>预检提示（{warnings.length}）</summary>
      {warnings.map((w,i)=><p key={i}>{w.message}</p>)}
    </details>}
    <div className="grow"/>
    <div className="notice"><Info/>{paused?'暂停点已保存，可在相同构建中继续。':'每次计算单独保存，原算例保持不变。'}</div>
  </>
}
