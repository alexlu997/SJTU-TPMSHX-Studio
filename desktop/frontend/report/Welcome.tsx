import {ArrowRight,KeyRound,PanelsTopLeft,FileText,ShieldCheck} from 'lucide-react'
import type {Profile,Thread} from './state'
import {healthText,healthy,providers} from './state'

// Decorative waves only. This is not a result plot.
function Weave(){
  return <svg className="weave" viewBox="0 0 300 132" aria-hidden="true">
    <defs><linearGradient id="weave-ink"><stop stopColor="#315de9"/><stop offset=".57" stopColor="#2784c8"/><stop offset="1" stopColor="#0ba6a1"/></linearGradient></defs>
    <g stroke="url(#weave-ink)" fill="none" strokeWidth="1.05">
      {Array.from({length:28},(_,i)=>{
        const t=i/27
        return <path key={i} d={Array.from({length:105},(_,k)=>{
          const u=k/104,x=18+226*u+38*t,y=49+36*t+Math.sin(10*u+3*t)*32*Math.sin(Math.PI*u)**.55+Math.cos(13*u-5*t)*7
          return (k?'L':'M')+x.toFixed(2)+' '+y.toFixed(2)
        }).join('')}/>
      })}
    </g>
  </svg>
}

export function Welcome({current,active,settings,workbench}:{current?:Thread;active?:Profile;settings:()=>void;workbench:()=>void}){
  const ready=!!active?.mask
  return <div className="rp-welcome">
    <div className="rp-intro">
      <div><div className="rp-kicker"><FileText/> TM1 · 工程报告</div>
        <h2>{current?.title??'从一份换热报告开始'}</h2>
        <p>{current?!healthy(current)?healthText[current.health!]+'，已保留原件。': '空白报告已保存到本机。可在左侧切换或管理报告。':
          ready?'模型设置已保存在本机。现在可新建空白报告，或前往工作台计算。':'先配置模型密钥，或直接使用完整的离线计算功能。'}</p>
      </div><Weave/>
    </div>
    <div className="rp-choices">
      <button onClick={settings} data-settings="welcome">
        <span className="rp-symbol">{ready?<ShieldCheck/>:<KeyRound/>}</span>
        <b>{ready?'管理模型与密钥':'配置模型与密钥'}</b><ArrowRight/>
        <span>{ready?providers[active.config.provider]+' · '+active.config.model:'OpenAI / DeepSeek / 自定义兼容服务'}</span>
      </button>
      <button onClick={workbench} data-direct>
        <span className="rp-symbol"><PanelsTopLeft/></span><b>直接进入离线工作台</b><ArrowRight/>
        <span>编辑算例、运行求解、查看结果 · 零 Token</span>
      </button>
    </div>
  </div>
}
