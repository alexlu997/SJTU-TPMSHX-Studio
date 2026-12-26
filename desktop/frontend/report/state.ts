import type {Case,Template} from '../data'

export type ReasoningEffort='none'|'minimal'|'low'|'medium'|'high'|'xhigh'|'max'
export type Model={id:string;display_name:string;reasoning:boolean;reasoning_effort?:ReasoningEffort}
export type Service={
  provider_id:string;display_name:string;base_url:string;trusted:boolean;protocol:'openai_chat_completions'|'openai_responses'
  proxy:'system_auto'|'explicit_https'|'direct';proxy_address:string;model:string;models:Model[]
}
export type Profile={service:Service;credential_id:string|null;health:'ok'|'missing'|'damaged';mask:string|null}
export type Settings={tool_capability?:{allowed:boolean;reason?:string;fix_hint?:string};version:number;active:string;services:Profile[]}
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
export type EffortStop={value:ReasoningEffort;label:string;short:string}
export type EffortProfile={stops:EffortStop[];defaultValue:ReasoningEffort}
export function effortProfile(providerId:string,protocol:Service['protocol'],modelId:string):EffortProfile{
  const id=modelId.toLowerCase()
  if(providerId==='deepseek'||/^deepseek/.test(id)){
    return {
      defaultValue:'high',
      stops:[
        {value:'low',label:'Low',short:'Low'},
        {value:'high',label:'High',short:'High'},
        {value:'max',label:'Max',short:'Max'},
      ]
    }
  }
  if(/(?:^|[-_/:.])gpt-6(?:$|[-_.:])|astra/.test(id)){
    const chatOnly=providerId==='openai'&&protocol==='openai_chat_completions'
    const stops:EffortStop[]=[
      {value:'low',label:'Light',short:'Light'},
      {value:'medium',label:'Medium',short:'Medium'},
      {value:'high',label:'High',short:'High'},
      {value:'xhigh',label:'Extra High',short:'Extra High'},
    ]
    if(!chatOnly)stops.push({value:'max',label:'Max',short:'Max'})
    return {defaultValue:'medium',stops}
  }
  if(/(?:^|[-_/:.])o[134](?:$|[-_.:])/.test(id)){
    return {
      defaultValue:'medium',
      stops:[
        {value:'low',label:'Low',short:'Low'},
        {value:'medium',label:'Medium',short:'Medium'},
        {value:'high',label:'High',short:'High'},
      ]
    }
  }
  return {
    defaultValue:'medium',
    stops:[
      {value:'low',label:'Light',short:'Light'},
      {value:'medium',label:'Medium',short:'Medium'},
      {value:'high',label:'High',short:'High'},
      {value:'xhigh',label:'Extra High',short:'Extra High'},
      {value:'max',label:'Max',short:'Max'},
    ]
  }
}
export function resolveEffort(profile:EffortProfile,saved?:ReasoningEffort){
  const fallback=Math.max(0,profile.stops.findIndex(s=>s.value===profile.defaultValue))
  if(!saved)return {index:fallback,stop:profile.stops[fallback],specified:false,legacyConflict:undefined as ReasoningEffort|undefined}
  const idx=profile.stops.findIndex(s=>s.value===saved)
  if(idx>=0)return {index:idx,stop:profile.stops[idx],specified:true,legacyConflict:undefined as ReasoningEffort|undefined}
  return {index:fallback,stop:profile.stops[fallback],specified:false,legacyConflict:saved}
}
export function needsResponsesProtocol(service?:Service,model?:Model){
  if(!service||service.provider_id!=='openai'||service.protocol!=='openai_chat_completions')return false
  const id=(model?.id??service.model).toLowerCase()
  const effort=model?model.reasoning_effort:service.models.find(m=>m.id===service.model)?.reasoning_effort
  return id.startsWith('gpt-6.3-astra')||effort==='max'
}
export function isModelReasoning(service?:Service,model?:Model){
  if(!service)return false
  const id=(model?.id??service.model).toLowerCase()
  return !!model?.reasoning||id==='deepseek-reasoner'||(service.provider_id==='openai'&&id.startsWith('gpt-6.3-astra'))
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
  if(kind==='open')return {kind,id:t.id,expected_hash:t.hash}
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

export function applyOptimisticService(data:Settings|undefined,service:Service):Settings|undefined{
  if(!data)return data
  const exists=data.services.some(p=>p.service.provider_id===service.provider_id)
  if(!exists)return data
  return {
    ...data,
    active:service.provider_id,
    services:data.services.map(p=>p.service.provider_id===service.provider_id?{...p,service}:p)
  }
}
