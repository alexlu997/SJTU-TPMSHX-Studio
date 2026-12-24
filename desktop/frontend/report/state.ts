import type {Case,Template} from '../data'

export type Provider='openai'|'deepseek'|'custom'
export type Config={provider:Provider;model:string;base:string;trusted:boolean;proxy:'system_auto'|'explicit_https'|'direct';proxy_address:string}
export type Profile={config:Config;credential_id:string|null;mask?:string|null}
export type Profiles={active:Provider|null;profiles:Profile[]}
export type Settings={profiles:Profiles;transport:[number,number]}
export type Thread={id:string;title:string;hidden:boolean;utc_ms:number;seq:number;hash:string;health?:'ok'|'truncated'|'corrupt'|'newer'|'unavailable'}
export type Action='open'|'visibility'|'clear'
export const providers={openai:'OpenAI',deepseek:'DeepSeek',custom:'自定义兼容服务'}
export const models={openai:['gpt-4o-mini','gpt-4o'],deepseek:['deepseek-chat','deepseek-reasoner'],custom:[]}
export const healthText={ok:'空白报告',truncated:'尾行不完整',corrupt:'日志损坏或顺序异常',newer:'来自更高版本，请升级',unavailable:'文件缺失或链接不安全'}
export function configFor(key:Provider,profiles:Profiles):Config{
  return profiles.profiles.find(p=>p.config.provider===key)?.config??{
    provider:key,model:models[key][0]??'',trusted:false,proxy:'system_auto',proxy_address:'',
    base:key==='openai'?'https://api.openai.com/v1':key==='deepseek'?'https://api.deepseek.com':''}
}
export function credential(config:Config,profiles:Profiles){
  return profiles.profiles.find(p=>p.config.provider===config.provider&&p.config.base===config.base&&p.credential_id)
}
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
