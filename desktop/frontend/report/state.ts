import type {Case,Template} from '../data'

export type ReasoningEffort='none'|'minimal'|'low'|'medium'|'high'|'xhigh'|'max'
export type Model={id:string;display_name:string;reasoning:boolean;reasoning_effort?:ReasoningEffort}
export type Service={
  provider_id:string;display_name:string;base_url:string;trusted:boolean;protocol:'openai_chat_completions'|'openai_responses'
  proxy:'system_auto'|'explicit_https'|'direct';proxy_address:string;model:string;models:Model[]
}
export type Profile={service:Service;credential_id:string|null;health:'ok'|'missing'|'damaged';mask:string|null}
export type Settings={version:number;active:string;services:Profile[]}
export function credential(service:Service,data:Settings){
  return data.services.find(p=>p.service.provider_id===service.provider_id&&p.service.base_url===service.base_url&&p.credential_id)
}
export function customService(id:string):Service{
  return {provider_id:id,display_name:'',protocol:'openai_chat_completions',base_url:'',trusted:false,
    proxy:'system_auto',proxy_address:'',models:[],model:''}
}
export const builtin=(id:string)=>id==='openai'||id==='deepseek'
const NON_CHAT_RE=/(?:^|[-_/:.])(text-embedding|embedding|tts|whisper|dall-e|moderation|davinci|babbage|curie|ada|sora|realtime|transcribe|gpt-image|rerank)(?:$|[-_.:0-9])/i
const REASONING_RE=/(?:^|[-_/:.])(deepseek-reasoner|deepseek-r1|deepseek-v4|deepseek-flash|qwq|o1|o3|o4|gpt-5|gpt-6)(?:$|[-_.:])|astra/i
export function isNonChatModel(id:string){
  return NON_CHAT_RE.test(id)
}
export function guessReasoning(id:string){
  return id==='deepseek-reasoner'||REASONING_RE.test(id)
}
export type EffortOption={value:''|ReasoningEffort;label:string}
export function effortOptions(providerId:string,modelId:string,current?:ReasoningEffort):EffortOption[]{
  const id=modelId.toLowerCase()
  let base:EffortOption[]
  if(providerId==='deepseek'||/^deepseek/.test(id)){
    base=[
      {value:'',label:'默认'},
      {value:'none',label:'关闭 (none)'},
      {value:'low',label:'low'},
      {value:'high',label:'high'},
      {value:'max',label:'max'},
    ]
  }else if(/(?:^|[-_/:.])gpt-6(?:$|[-_.:])|astra/.test(id)){
    base=[
      {value:'',label:'默认'},
      {value:'low',label:'light (low)'},
      {value:'medium',label:'medium'},
      {value:'high',label:'high'},
      {value:'xhigh',label:'xhigh'},
      {value:'max',label:'max'},
    ]
  }else if(/(?:^|[-_/:.])o[134](?:$|[-_.:])/.test(id)){
    base=[
      {value:'',label:'默认'},
      {value:'low',label:'low'},
      {value:'medium',label:'medium'},
      {value:'high',label:'high'},
    ]
  }else{
    base=[
      {value:'',label:'默认'},
      {value:'none',label:'关闭 (none)'},
      {value:'minimal',label:'minimal'},
      {value:'low',label:'low'},
      {value:'medium',label:'medium'},
      {value:'high',label:'high'},
      {value:'xhigh',label:'xhigh'},
      {value:'max',label:'max'},
    ]
  }
  if(current&&!base.some(o=>o.value===current))return [...base,{value:current,label:current}]
  return base
}
export function isModelReasoning(service?:Service,model?:Model){
  return !!service&&(!!model?.reasoning||service.model==='deepseek-reasoner')
}
export function addModels(s:Service,models:Model[]):Service{
  const unique=new Map(s.models.map(m=>[m.id,m]))
  for(const m of models)if(!unique.has(m.id))unique.set(m.id,m)
  return {...s,models:Array.from(unique.values()),model:s.model||models[0]?.id||''}
}
export type Thread={status?:string;id:string;title:string;hidden:boolean;utc_ms:number;seq:number;hash:string;health?:'ok'|'truncated'|'corrupt'|'newer'|'unavailable'}
export type Action='open'|'visibility'|'clear'
export const healthText={ok:'空白报告',truncated:'尾行不完整',corrupt:'日志损坏或顺序异常',newer:'来自更高版本，请升级',unavailable:'文件缺失或链接不安全'}
export function threadAction(kind:Action,t:Thread){
  const ref={kind,id:t.id,hash:t.hash}
  return kind==='visibility'?{...ref,hidden:!t.hidden}:ref
}
export function visibleThreads(rows:Thread[],hidden:boolean){
  return rows.filter(t=>t.hidden===hidden)
}
export const healthy=(t:Thread)=>t.health===undefined||t.health==='ok'
export function examples(cases:Template[]){
  return ['shanghai-2d','shanghai-3d','air-2d','air-3d'].flatMap(id=>cases.filter(t=>t.id===id))
}

// The four built-in templates use +X and -Y. Project the actual B windows onto X.
export function thumbnail(c:Case){
  const {L_dom_m:x,H_dom_m:y,Lz_m:z}=c.geometry
  const depth=c.solver.Nz>1?z!:0
  const window=(end:'in'|'out')=>{
    const width=Number(c.bc_B[end+'_w'])
    const center=Number(c.bc_B[end+'_ctr'])
    return width>0?[(center-width/2)/x,(center+width/2)/x]:[0,1]
  }
  const mm=(m:number)=>Number((1000*m).toFixed(6))
  return {x,y,depth,inlet:window('in'),outlet:window('out'),
    dimensions:(depth?[x,y,depth]:[x,y]).map(mm).join('×')+' mm'}
}

export function menuPosition(anchor:{right:number;bottom:number;top:number},size:{width:number;height:number},viewport:{width:number;height:number}){
  const margin=8,below=anchor.bottom+4
  const clamp=(n:number,max:number)=>Math.max(margin,Math.min(n,max-margin))
  return {left:clamp(anchor.right-size.width,viewport.width-size.width),
    top:clamp(below+size.height+margin<=viewport.height?below:anchor.top-size.height-4,viewport.height-size.height)}
}

export function selectedThread(rows:Thread[],id?:string){
  return rows.find(t=>t.id===id&&!t.hidden)
}
