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
export function selectedThread(rows:Thread[],id?:string){
  return rows.find(t=>t.id===id&&!t.hidden)
}
