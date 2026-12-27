import {memo,useId,useMemo} from 'react'
import {FileWarning,Plus,Upload} from 'lucide-react'
import {fluids,type Case,type Template} from '../data'
import {period,section} from '../sections'
import {examples,healthy,healthText,thumbnail,type Thread} from './state'

const Preview=memo(function Preview({config}:{config:Case}){
  const id=useId()
  const {x,y,depth,inlet,outlet}=thumbnail(config)
  const {tpms,L_cell_mm:cell,t_wall_mm:wall}=config.geometry
  const paths=useMemo(()=>section(tpms,cell,wall,0,1,0),[tpms,cell,wall])
  const scale=Math.min(148/(x+depth*.66),72/(y+depth*.39+(depth?x*.2:0)))
  const w=x*scale,h=y*scale,dx=depth*scale*.66,dy=depth*scale*.39,rise=depth?w*.2:0
  const red='#d9480f',blue='#1d64d8'
  function arrow(x:number,y:number,vertical=false){
    return <path d="M-8 -1.2H1V-4L8 0 1 4V1.2H-8Z" fill={vertical?blue:red}
      transform={`translate(${x} ${y}) rotate(${vertical?90:0})`}/>
  }
  function port([a,b]:number[],bottom:boolean){
    const mid=(a+b)/2
    return <g transform={`translate(0 ${bottom?h:0})`}>
      {depth>0&&!bottom&&<path d={`M${a*w} ${a*rise}l${dx} ${-dy} ${(b-a)*w} ${(b-a)*rise} ${-dx} ${dy}Z`}
        fill={blue} fillOpacity=".18" stroke={blue} strokeWidth=".85"/>}
      <line x1={a*w} x2={b*w} y1={a*rise} y2={b*rise} stroke={blue} strokeWidth="2.8"/>
      {arrow(w*mid+(bottom?0:dx/2),mid*rise+(bottom?12:-dy/2-12),true)}
    </g>
  }
  return <svg aria-hidden="true" viewBox="0 0 200 110" className="example-art">
    <defs><pattern id={id} width={period} height={period} patternUnits="userSpaceOnUse"
      patternTransform={`scale(${Math.max(8,cell*scale/1000)/period})`}>
      {paths.map((d,i)=><path key={i} d={d} fill="none" stroke="#b5bac6" strokeWidth="2.8" strokeLinecap="round"/>)}
    </pattern></defs>
    <g transform={`translate(${100-(w+dx)/2} ${55-(h+rise-dy)/2})`} strokeLinejoin="round">
      {depth>0&&<>
        <path d={`M0 0l${dx} ${-dy} ${w} ${rise} ${-dx} ${dy}Z`} fill="#eff0f4" stroke="#9ea4b2"/>
        <path d={`M${w} ${rise}l${dx} ${-dy}v${h}l${-dx} ${dy}Z`} fill="#fde6dc" stroke={red} strokeWidth="1.2"/>
      </>}
      <g transform={`matrix(1 ${rise/w} 0 1 0 0)`}>
        <rect width={w} height={h} fill="#fff" stroke="#9399a8"/>
        <rect width={w} height={h} fill={`url(#${id})`} opacity=".58"/>
      </g>
      {port(inlet,false)}{port(outlet,true)}
      <path d={`M0 0v${h}M${w} ${rise}v${h}`} stroke={red} strokeWidth="2.8"/>
      {arrow(-13,h/2)}{arrow(w+dx+13,h/2+rise-dy/2)}
    </g>
  </svg>
})

type Props={
  connection?:string;current?:Thread;settings?:()=>void;cases:Template[];children:React.ReactNode
  create:()=>void;busy:boolean;openCase?:(template?:Template)=>void
}

export function Welcome({connection,current,children,settings,cases,create,busy,openCase}:Props){
  const damaged=current&&!healthy(current)
  return <div className="rp-welcome">
    {damaged?<div className="rp-damaged">
      <FileWarning/><h2>{healthText[current.health!]}</h2>
      <p>这份报告已设为只读，原始日志仍保存在本机。可新建报告或选择其他报告。</p>
      <div><button className="primary" disabled={busy} onClick={create}><Plus/>新建报告</button><button onClick={settings}>模型与密钥</button></div>
    </div>:<>
      <h1>从一个算例开始</h1>
      <p>{current?'未命名报告 · 空白报告已保存在本机。':'发送时将向所选模型提供对话和引用数据。也可直接选择算例，离线计算。'}</p>
      {children}
    </>}
    <div className="example-heading"><h2>内置算例</h2>
      <button data-home-import disabled={!openCase} onClick={()=>openCase?.()}><Upload/>导入 JSON</button>
    </div>
    {connection&&<p role="status">{connection}</p>}
    <div className="rp-choices">{examples(cases).map(t=>
      <button key={t.id} data-example={t.id} disabled={!openCase} onClick={()=>openCase?.(t)}>
        <Preview config={t.config}/>
        <span><strong>{t.label}</strong><small>{fluids(t.config)} · {thumbnail(t.config).dimensions}</small></span>
      </button>
    )}</div>
  </div>
}
