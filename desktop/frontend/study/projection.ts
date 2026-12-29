import type {Check, Choice, Dot, Grid, Key, Kind, Mode, Pick, Preview, Receipt, Ref, Row, Sample, Search, Source, State, Track, View, XY} from './types'
import type {NtopBuildReceipt, NtopCaps, NtopCheck, NtopCheckResult, NtopPhase, NtopTarget, Snap} from './types'

export const phases:Record<State,string> = {
  submitted:'已受理',running:'执行中',stopping:'正在停止',settling:'正在收尾',publishing:'正在发布',
  completed:'已完成',paused:'已暂停',cancelled:'已取消',failed:'失败',interrupted:'已中断',lost:'待核对'
}
export const tasks:Record<Kind,string> = {
  seed:'读取基准',quick:'快速选型',quick_verify:'选型复核',parametric:'参数化优化',continuous:'连续场优化',
  fine:'三维复核',resume:'继续优化',load:'载入构型',preview:'预览逆向包',export:'生成逆向包',
  ntop_check:'检查 nTop 环境',ntop_build:'nTop 建模'
}
export const ntopPhases:Record<NtopPhase,string>={
  checking:'正在检查环境',revalidating:'正在复核来源与环境',packing:'正在封装输入',uploading:'正在上传到工位',
  queued:'工位排队中',modeling:'正在建模',downloading:'正在下载结果',auditing:'正在核验体积与探针',
  publishing:'正在核对保存结果',reconciling:'正在复核本地交付'
}
export function ntopProgress(s:Snap){
  if(s.settled)return phases[s.state]
  if(s.state==='publishing')return ntopPhases.publishing
  if(s.cancel_requested||s.state==='stopping')return '正在取消，等待执行端确认'
  return s.progress?.phase?ntopPhases[s.progress.phase]:phases[s.state]
}
export const canCancel=(s:Snap)=>!s.settled&&!s.cancel_requested&&s.actions.includes('cancel')&&
  (s.state==='submitted'||s.state==='running')&&s.progress?.phase!=='publishing'
export const goals:Record<Mode,string> = {pareto_q_dp:'换热与压降',min_mass:'最小质量',min_volume:'最小体积'}
export const methods:Record<Search['method'],string> = {sobol:'Sobol 采样',qlognehvi:'qLogNEHVI',qlognei:'qLogNEI'}
export const checks:Record<Check,string> = {
  pending_fine_check:'待精细复核',passed_formal:'正式复核通过',passed_exploration:'探索复核通过',
  flipped:'复核翻转',fine_failed_physical:'精网格物理核查失败',fine_missing_or_corrupt:'复核证据缺失或损坏',
  not_run:'未复核',recomputed:'已独立复算'
}
export const tracks:Record<Track,string> = {
  formal:'正式推荐',exploration:'探索推荐',not_final_checked:'未最终核查',pending_fine_check:'待复核',none:'无推荐'
}
export const variants = {screening:'筛选构型',raw:'原始',rounded:'取整',field:'连续场',verified:'三维复核'}
export const grids = {screening:'筛选',coarse:'粗网格',fine:'精网格'}
export const labels = {'min-V':'最小体积','min-wt':'最小质量','min-dP':'最小热侧相对压降'}
export const layers = {raw:'原始粗网格',rounded:'取整粗网格',fine:'取整精网格'}
export type Layer = keyof typeof layers
export function choiceForLayer(choices:Choice[],layer:Layer|undefined,continuous:boolean){
  if(!layer)return choices.length?0:-1
  return choices.findIndex(({pick})=>pick.grid===(layer==='fine'?'fine':'coarse')&&
    pick.variant===(continuous?'field':layer==='raw'?'raw':'rounded'))
}
export const choiceLabel = (p:{condition_id:string;grid:Pick['grid'];variant:Pick['variant']}) =>
  (p.condition_id==='current'?'当前工况':'工况 '+p.condition_id)+' · '+variants[p.variant]+(p.grid==='screening'?'':' · '+grids[p.grid])
export function format(n:number|null|undefined,digits=5){
  if(n==null||!Number.isFinite(n))return '无有效值'
  const rounded=Number(n.toPrecision(digits))
  return Number.isFinite(rounded)?String(rounded):n.toExponential(digits-1)
}
export const pct = (x:number|null) => x==null||!Number.isFinite(x)?'无有效值':format(x*100)+'%'
export const sameRef = (a:Ref|null,b:Ref|null) => !!a&&!!b&&a.study_id===b.study_id&&a.attempt_id===b.attempt_id&&
  a.revision===b.revision&&a.evidence_sha256===b.evidence_sha256
export const sameKey = (a:Key,b:Key) => sameRef(a.ref,b.ref)&&a.index===b.index&&a.row_sha256===b.row_sha256
export const samePick = (a:Pick,b:Pick) => sameKey(a.key,b.key)&&a.grid===b.grid&&a.variant===b.variant&&a.condition_id===b.condition_id
export const sameSource = (a:Source,b:Source) => a.kind==='run'
  ? b.kind==='run'&&a.job_id===b.job_id&&a.row_version===b.row_version&&a.result_id===b.result_id
  : b.kind==='candidate'&&samePick(a.pick,b.pick)
export const canResume = (v:View) => !v.read_only&&!v.item.read_only&&v.can_resume&&v.attempt_state==='paused'&&v.item.family!=='quick'&&
  v.item.integrity==='valid'&&sameRef(v.ref,v.item.head)
export const canUse = (view:View) => !view.partial&&view.attempt_state==='completed'&&!!view.ref&&view.item.integrity==='valid'

export const columns = {volume:'体积 / m³',mass:'质量 / kg',dp_hot:'热侧压降 / %',dp_cold:'冷侧压降 / %'}
export type Sort = keyof typeof columns
export function quickValue(row:Row,by:Sort) {
  const value={volume:row.volume_m3,mass:row.mass_kg,dp_hot:row.dp_hot_frac,dp_cold:row.dp_cold_frac}[by]
  return value!=null&&Number.isFinite(value)&&value>0?value:null
}
export function rankRows(rows:Row[],by:Sort,descending=false) {
  function rank(row:Row){
    return row.status==='completed'&&row.mark.feasible&&quickValue(row,by)!=null?row.rank?.[by]:null
  }
  return rows.slice().sort((a,b)=>{
    const x=rank(a),y=rank(b)
    if(x==null||y==null)return x==null&&y==null?a.key.index-b.key.index:x==null?1:-1
    return (descending?y-x:x-y)||a.key.index-b.key.index
  })
}

export function numberInput(raw:string,label:string,positive=true) {
  const value=Number(raw)
  if(!/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(raw.trim())||!Number.isFinite(value)||positive&&value<=0)
    throw Error(label+'请填写'+(positive?'正数':'有限数值')+'。')
  return value
}
export function integer(raw:string,label:string,min=1,max=Number.MAX_SAFE_INTEGER) {
  const value=Number(raw)
  if(!/^\d+$/.test(raw.trim())||!Number.isSafeInteger(value)||value<min||value>max)
    throw Error(label+'请填写'+(max===Number.MAX_SAFE_INTEGER?(min?'正':'非负'):min+' 至 '+max+' 的')+'整数。')
  return value
}
export function gridInput(raw:string,required=false):Grid|null {
  if(!required&&!raw.trim())return null
  const parts=raw.trim().split(/[,，×xX\s]+/)
  if(parts.length!==3)throw Error('请依次填写 x、y、z 三个方向的格数。')
  return parts.map(v=>integer(v,'网格',2)) as Grid
}
export function sampleCount(counts:Grid,sampling:'cell_centres'|'boundaries',dimension:2|3,max:number) {
  let total=1
  if(counts.length!==3||dimension===2&&counts[2]!==1)throw Error('二维采样的 z 点数必须为 1。')
  const limit=Math.min(1_000_000,max)
  counts.forEach((value,index)=>{
    if(!Number.isSafeInteger(value)||value<1)throw Error('采样分辨率必须是正整数。')
    if(index<dimension&&sampling==='boundaries'&&value<2)throw Error('边界采样的每个有效轴至少需要 2 点。')
    if(value>Math.floor(limit/total))throw Error('总采样点数不得超过 '+limit.toLocaleString('zh-CN')+'。')
    total*=value
  })
  return total
}
export const sha=(h:unknown):h is string=>typeof h==='string'&&/^[a-f0-9]{64}$/.test(h)
export const packageNames=['Lfield.csv','tfield.csv','geometry.csv','controls.csv','ports.csv','ntop_mapping.json','provenance.json']
export function phaseFiles(implicit:boolean){
  return [...packageNames.slice(0,5),'phase_x.csv','phase_y.csv','phase_z.csv','grad_phase_x.csv','grad_phase_y.csv',
    'grad_phase_z.csv','ntop_formula_zh.md',...(implicit?['tpms_implicit.csv']:[]),...packageNames.slice(-2)]
}
const equal=(a:unknown,b:unknown)=>JSON.stringify(a)===JSON.stringify(b)
// Keep a blocked diagnostic visible even if the Worker cannot build the optional grid.
export function samePreview(p:Preview,source:Source,s:Sample,dimension:2|3,max:number){
  const actual=p.sample
  return sameSource(p.stamp.source,source)&&p.source_dimension===dimension&&p.dimension===dimension&&p.geometry_dimension===3&&
    actual.route===s.route&&actual.sampling===s.sampling&&actual.extrusion_depth_mm===s.extrusion_depth_mm&&
    actual.min_wall_mm===s.min_wall_mm&&equal(actual.counts,s.counts)&&equal(actual.implicit_counts,s.implicit_counts)&&
    p.point_count===sampleCount(s.counts,s.sampling,3,max)&&p.implicit.requested===!!s.implicit_counts
}
const publishableQc=(s:unknown)=>s==='pass'||s==='warn'
export function canPublish(p:Preview):p is Preview&{preview_token:string}{
  return p.export_allowed===true&&sha(p.preview_token)&&sha(p.plan_sha256)&&sha(p.phase_plan_sha256)&&
    p.qc.export_allowed===true&&publishableQc(p.qc.state)&&publishableQc(p.qc.core)&&
    !!p.qc.wall&&publishableQc(p.qc.wall.state)&&
    Array.isArray(p.qc.failures)&&p.qc.failures.length===0&&
    Array.isArray(p.qc.unresolved)&&p.qc.unresolved.length===0&&
    Number.isSafeInteger(p.estimated_bytes)&&p.estimated_bytes>0&&p.estimated_bytes<=536870912&&
    p.checks.geometry&&p.checks.source&&p.checks.coordinates&&p.checks.fields&&p.checks.domain&&p.checks.ports&&
    p.port_count===4&&p.ports.length===4&&Date.parse(p.expires_utc)>Date.now()&&
    p.implicit.requested===!!p.sample.implicit_counts&&(!p.implicit.requested||p.implicit.eligible===true)&&
    equal(p.ordered_names,phaseFiles(p.implicit.requested))&&
    (p.warnings_zh.length>0?sha(p.warning_sha256):p.warning_sha256===null)
}
export function canBuild(p:Preview):p is Preview&{preview_token:string}{
  const source=p.stamp.source
  return p.sample.route==='phase_v2'&&!(source.kind==='candidate'&&source.pick.grid==='screening')&&
    canPublish(p)&&p.qc.coverage==='full_voxel'&&p.qc.wall?.certified===true&&
    (!Object.hasOwn(p.qc,'continuous_topology')||p.qc.continuous_topology?.certified===true)
}
export const supportsBuild=(caps?:NtopCaps)=>!!caps&&caps.modes.some(m=>m==='local'||m==='remote')&&
  caps.stages.some(s=>s==='shell_ntop'||s==='phase_ntop')
export const isId=(s:unknown):s is string=>typeof s==='string'&&/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(s)
function closed(o:object,fields:string){
  const keys=fields.split(' ')
  return !!o&&typeof o==='object'&&!Array.isArray(o)&&Object.keys(o).length===keys.length&&keys.every(k=>Object.hasOwn(o,k))
}
export function validTarget(t:NtopTarget){
  return t?.stage==='phase_ntop'?closed(t,'stage'):t?.stage==='shell_ntop'&&closed(t,'stage t_shell_mm')&&
    Number.isFinite(t.t_shell_mm)&&t.t_shell_mm>0.2
}
function sameTarget(t:NtopTarget,other:NtopTarget){
  return t.stage===other.stage&&(t.stage==='phase_ntop'||other.stage==='shell_ntop'&&other.t_shell_mm===t.t_shell_mm)
}
const version=(s:string)=>typeof s==='string'&&/^\d+\.\d+\.\d+$/.test(s)
export function validCheckResult(c:NtopCheckResult,request:NtopCheck,p:Preview,caps:NtopCaps){
  if(!closed(c,'check_id mode target stage topology template engine_version plan_K template_K template_sha256 '+
    'template_verified schema_verified schema_sha256 execution_sha256 policy_sha256 expires_utc'+
    (request.mode==='remote'?' transfer_sha256':'')))return false
  const until=Date.parse(c.expires_utc),now=Date.now()
  return canBuild(p)&&p.plan_sha256===request.plan_sha256&&p.preview_token===request.preview_token&&
    isId(c.check_id)&&c.mode===request.mode&&caps.modes.includes(c.mode)&&validTarget(c.target)&&sameTarget(c.target,request.target)&&
    c.stage===c.target.stage&&caps.stages.includes(c.stage)&&c.topology===p.topology&&['Gyroid','Diamond'].includes(c.topology)&&
    version(c.engine_version)&&typeof c.template==='string'&&/^[\w-]+\.ntop$/.test(c.template)&&
    c.template_verified===true&&c.schema_verified===true&&[4,8,12].includes(c.plan_K)&&c.template_K===4&&
    [c.execution_sha256,c.template_sha256,c.schema_sha256,c.policy_sha256].every(sha)&&c.policy_sha256===caps.policy_sha256&&
    (c.mode==='local'||c.mode==='remote'&&sha(c.transfer_sha256))&&typeof c.expires_utc==='string'&&
    /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z$/.test(c.expires_utc)&&
    until>now&&until<=Math.min(Date.parse(p.expires_utc),now+1000*Math.min(300,caps.check_ttl_s))
}
const bounded=(n:number,max:number)=>Number.isFinite(n)&&n>=0&&n<=max
function validProbes(p:NtopBuildReceipt['probes']){
  return closed(p,'count passed diagnostics foot_points max_xyz_mm max_phase_rad max_grad_rel max_surface_frac max_error_rows')&&
    p.passed===true&&Number.isSafeInteger(p.count)&&p.count>0&&typeof p.diagnostics==='boolean'&&typeof p.foot_points==='boolean'&&
    bounded(p.max_xyz_mm,0.0001)&&Number.isFinite(p.max_phase_rad)&&p.max_phase_rad>=0&&p.max_phase_rad<0.01&&
    bounded(p.max_grad_rel,0.01)&&bounded(p.max_surface_frac,0.02)&&closed(p.max_error_rows,'xyz gradient phase surface')&&
    Object.values(p.max_error_rows).every(i=>Number.isSafeInteger(i)&&i>=0&&i<p.count)
}
// Retain the expected public evidence without either input ticket.
export function buildEvidence(check:NtopCheckResult,preview:Preview){
  const {target,mode,execution_sha256,template_sha256,engine_version,topology}=check
  return {target,mode,execution_sha256,template_sha256,engine_version,topology,
    plan_sha256:preview.plan_sha256,bundle_count:preview.ordered_names.length,warnings_zh:preview.warnings_zh}
}
export type BuildEvidence=ReturnType<typeof buildEvidence>&{
  delivery?:{receipt_sha256:string;tree_sha256:string;provenance_sha256:string}
}
// A cold recovery has no live preview. Rust rechecks the journal and the complete directory.
export function validBuildReceipt(r:NtopBuildReceipt,id:string,plan?:string,expected?:BuildEvidence){
  const shell=r?.stage==='shell_ntop'
  if(!closed(r,'format request_id mode stage topology engine_version template_sha256 plan_sha256 execution_sha256 tree_sha256 '+
    'receipt_sha256 provenance_sha256 bundle_count model_bytes folder_label reveal_token warnings_zh volumes_mm3 closure_rel probes'+
    (shell?' t_shell_mm':'')))return false
  if(expected&&(!sameTarget(expected.target,r)||r.mode!==expected.mode||r.execution_sha256!==expected.execution_sha256||
    r.template_sha256!==expected.template_sha256||r.engine_version!==expected.engine_version||r.topology!==expected.topology||
    r.plan_sha256!==expected.plan_sha256||r.bundle_count!==expected.bundle_count||!equal(r.warnings_zh,expected.warnings_zh)))return false
  const prior=expected?.delivery
  if(prior&&(prior.receipt_sha256!==r.receipt_sha256||prior.tree_sha256!==r.tree_sha256||prior.provenance_sha256!==r.provenance_sha256))return false
  return r.format==='tm1.ntop-build/1'&&isId(id)&&r.request_id===id&&(plan===undefined||r.plan_sha256===plan)&&
    [r.plan_sha256,r.execution_sha256,r.template_sha256,r.tree_sha256,r.receipt_sha256,r.provenance_sha256].every(sha)&&
    (r.reveal_token===null||sha(r.reveal_token))&&typeof r.folder_label==='string'&&r.folder_label.startsWith('nTop-建模结果-')&&
    isId(r.folder_label.slice('nTop-建模结果-'.length))&&(r.mode==='local'||r.mode==='remote')&&version(r.engine_version)&&
    (r.topology==='Gyroid'||r.topology==='Diamond')&&(r.bundle_count===14||r.bundle_count===15)&&
    Number.isSafeInteger(r.model_bytes)&&r.model_bytes>0&&r.model_bytes<=67108864&&Array.isArray(r.warnings_zh)&&
    r.warnings_zh.every(w=>typeof w==='string')&&Array.isArray(r.volumes_mm3)&&r.volumes_mm3.length===(shell?5:3)&&
    r.volumes_mm3.every(v=>Number.isFinite(v)&&v>0)&&(r.stage==='phase_ntop'||r.stage==='shell_ntop'&&
      Number.isFinite(r.t_shell_mm)&&r.t_shell_mm>0.2&&r.volumes_mm3[1]>=r.volumes_mm3[0])&&
    bounded(r.closure_rel,0.005)&&validProbes(r.probes)
}
export async function warningDigest(planSha:string,warnings:string[]):Promise<string|null>{
  if(!warnings.length)return null
  const bytes=new TextEncoder().encode(JSON.stringify([planSha,warnings]))
  const buf=await crypto.subtle.digest('SHA-256',bytes)
  return Array.from(new Uint8Array(buf),b=>b.toString(16).padStart(2,'0')).join('')
}
export function matchesPlan(p:Preview,source:Source,s:Sample,dimension:2|3,max:number){
  return samePreview(p,source,s,dimension,max)&&canPublish(p)
}
export function saveRequest(p:Preview,request_id:string,confirmed?:string){
  if(!canPublish(p)||p.warning_sha256!==(confirmed??null))throw Error('请重新预览，并确认当前方案的全部警告。')
  return {request_id,plan_sha256:p.plan_sha256,preview_token:p.preview_token,
    ...(p.warning_sha256?{confirmed_warning_sha256:p.warning_sha256}:{})}
}
export function validReceipt(r:Receipt,id:string,plan:string,preview?:Preview) {
  const v2=r.format==='tm1.ntop-reverse-mapping/2'
  if(v2?typeof r.include_implicit!=='boolean':r.format!=null||r.include_implicit!=null)return false
  const names=v2?phaseFiles(!!r.include_implicit):packageNames
  if(preview&&(!v2||r.include_implicit!==preview.implicit.requested||!equal(names,preview.ordered_names)||
      r.warning_sha256!==preview.warning_sha256||!equal(r.warnings_zh,preview.warnings_zh)))return false
  return r.request_id===id&&sha(plan)&&r.plan_sha256===plan&&r.files.length===names.length&&
    r.files.every((f,i)=>f.name===names[i]&&Number.isSafeInteger(f.bytes)&&f.bytes>0&&sha(f.sha256))&&
    r.files.reduce((n,f)=>n+f.bytes,0)<=536870912&&r.provenance_sha256===r.files.at(-1)!.sha256
}

export type ChartPoint = {
  index:number;xy:XY|null;feasible:boolean|null;front:boolean;checked:boolean;flipped:boolean
  formal?:boolean|null;exploration?:boolean|null;formalFront?:boolean;explorationFront?:boolean;recommended?:boolean
}
export function frontOrder(view:View,layer:Layer){
  if(view.item.mode!=='pareto_q_dp'||layer==='rounded')return []
  return layer==='fine'?view.verified_order:view.front_order
}
export function projectDots(dots:Dot[],layer:Layer):ChartPoint[] {
  return dots.map(dot=>{
    const {key,mark}=dot,xy=dot[layer],flags=xy&&dot.layers[layer]
    return {
      index:key.index,xy,feasible:flags?.feasible??null,front:!!flags?.front,
      formal:flags?.formal_eligible,exploration:flags?.exploration_eligible,formalFront:!!flags?.formal_front,explorationFront:!!flags?.exploration_front,
      recommended:!!flags&&layer==='fine'&&mark.recommended,
      checked:!!flags&&!!mark.check&&['passed_formal','passed_exploration','flipped','fine_failed_physical','recomputed'].includes(mark.check),
      flipped:!!flags&&mark.check==='flipped'
    }
  })
}
export function scale(values:number[],start:number,end:number,count:number){
  const lo=Math.min(...values),hi=Math.max(...values)
  if(lo===hi)return {ticks:[lo],at:()=>(start+end)/2}
  const divisor=Number.isFinite(hi-lo)?1:2
  const at=(x:number)=>start+(x/divisor-lo/divisor)/(hi/divisor-lo/divisor)*(end-start)
  const ticks=Array.from({length:count},(_,i)=>i===0?lo:i===count-1?hi:
    lo*(1-i/(count-1))+hi*(i/(count-1)))
  return {ticks:[...new Set(ticks)],at}
}
export function chartLayout(points:ChartPoint[],order:number[],width:number,height:number) {
  const valid=points.filter((p):p is ChartPoint&{xy:XY}=>!!p.xy&&Number.isFinite(p.xy.x)&&Number.isFinite(p.xy.y))
  if(!valid.length)return null
  const x=scale(valid.map(p=>p.xy.x),86,width-36,Math.max(2,Math.min(6,Math.floor((width-110)/100)+1)))
  const y=scale(valid.map(p=>p.xy.y),height-35,20,Math.max(2,Math.min(5,Math.floor(height/55))))
  const groups=new Map<string,number[]>()
  const dots=valid.map(p=>{
    const id=p.xy.x+','+p.xy.y
    if(!groups.has(id))groups.set(id,[])
    const group=groups.get(id)!
    group.push(p.index)
    return {...p,cx:x.at(p.xy.x),cy:y.at(p.xy.y),group}
  })
  const lookup=new Map(dots.map(p=>[p.index,p]))
  const lines=order.slice(1).flatMap((index,i)=>{
    const a=lookup.get(order[i]),b=lookup.get(index)
    return a&&b?[[a,b]]:[]
  })
  return {x,y,dots,lookup,lines}
}

type Position={cx:number;cy:number}
export function tooltipPosition(point:Position,dots:Position[],width:number,height:number){
  const w=Math.min(194,Math.floor(width/2)-20),h=104
  const left=point.cx<width/2?width-w-5:5
  const top=Math.max(4,Math.min(point.cy-44,height-h-4))
  let best={left,top,width:w},score=Infinity
  for(const x of [left,5,width-w-5])for(const y of [top,4,height-h-4]){
    const hits=(p:Position)=>p.cx>x-14&&p.cx<x+w+14&&p.cy>y-14&&p.cy<y+h+14
    if(hits(point))continue
    const count=dots.filter(hits).length
    if(count<score){best={left:x,top:y,width:w};score=count}
    if(!score)return best
  }
  return best
}
