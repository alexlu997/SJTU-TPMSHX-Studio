import type {Check, Choice, Dot, Grid, Key, Kind, Mode, Pick, Preview, Receipt, Ref, Row, Sample, Search, Source, State, Track, View, XY} from './types'

export const phases:Record<State,string> = {
  submitted:'已受理',running:'执行中',stopping:'正在停止',settling:'正在收尾',publishing:'正在发布',
  completed:'已完成',paused:'已暂停',cancelled:'已取消',failed:'失败',interrupted:'已中断',lost:'待核对'
}
export const tasks:Record<Kind,string> = {
  seed:'读取基准',quick:'快速选型',quick_verify:'选型复核',parametric:'参数化优化',continuous:'连续场优化',
  fine:'三维复核',resume:'继续优化',load:'载入构型',preview:'预览逆向包',export:'生成逆向包'
}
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
export const canResume = (v:View) => v.can_resume&&v.attempt_state==='paused'&&v.item.family!=='quick'&&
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
export function sampleCount(counts:Grid,sampling:Sample['sampling'],dimension:2|3,max:number) {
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
export function matchesPlan(p:Preview,source:Source,s:Sample,dimension:2|3,max:number) {
  return sameSource(p.stamp.source,source)&&p.dimension===dimension&&p.sample.sampling===s.sampling&&
    p.sample.extrusion_depth_mm===s.extrusion_depth_mm&&s.counts.every((n,i)=>p.sample.counts[i]===n)&&
    p.point_count===sampleCount(s.counts,s.sampling,dimension,max)&&p.port_count===4&&p.ports.length===4&&
    p.checks.source&&p.checks.coordinates&&p.checks.fields&&p.checks.domain&&p.checks.ports&&Date.parse(p.expires_utc)>Date.now()
}
export const packageNames=['Lfield.csv','tfield.csv','geometry.csv','controls.csv','ports.csv','ntop_mapping.json','provenance.json']
export function validReceipt(r:Receipt,id:string,plan:string) {
  return r.request_id===id&&r.plan_sha256===plan&&r.files.length===packageNames.length&&
    r.files.every((f,i)=>f.name===packageNames[i]&&Number.isSafeInteger(f.bytes)&&f.bytes>0&&/^[0-9a-f]{64}$/.test(f.sha256))&&
    r.provenance_sha256===r.files[6].sha256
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
