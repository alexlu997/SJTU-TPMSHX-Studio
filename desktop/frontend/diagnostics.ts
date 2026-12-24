type Summary={reason:string;advice:string}

// run_control/run_warnings.py reports global extrema and a separate worst snapshot.
const number=String.raw`[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?`
const extreme=new RegExp('^\\(('+number+'), \\(([\\d, ]*)\\)\\)$','i')
const range=/^(.+): (Re|Pr|T|inlet u|cell length|wall thickness) source range \(([^,]+), ([^)]+)\) (-|K|m\/s|mm); view=([^,]+), side=([AB]|unbound), stage=[^,]+, layout=([^;]+), sample=(scalar|array\([\d, ]+\)); finite extrema across observations: min=(.+?), max=(.+?) \(value, index\); worst single snapshot: low=(\d+), high=(\d+), outside=(\d+)\/(\d+) \((\d+\.\d{2}%) of sampled values\); peak nonfinite in one snapshot=(\d+)\/(\d+) \(not classified inside range\)\.$/
const quantities:Record<string,string>={Re:'雷诺数 Re',Pr:'普朗特数 Pr',T:'物性温度','inlet u':'阻力标定入口速度','cell length':'胞元尺寸','wall thickness':'壁厚'}

function describeRange(match:RegExpMatchArray):Summary|undefined{
  const [,label,quantity,lo,hi,unit,view,side,layout,sample,min,max,low,high,out,size,pct,bad,total]=match
  const counts=[low,high,out,size,bad].map(Number)
  if(![+lo,+hi].every(Number.isFinite)||+lo>=+hi||!counts.every(Number.isSafeInteger)||!+size||
      size!==total||+low + +high!==+out||+out>+size||+bad>+size||(!+out&&!+bad)||
      Math.abs(parseFloat(pct)-100*+out/+size)>.005001)return
  const dims=sample.match(/\d+/g)?.map(Number)??[]
  if(dims.reduce((a,b)=>a*b,1)!==+size)return
  const bounds:string[]=[]
  for(const [raw,count,name] of [[min,low,'最低'],[max,high,'最高']] as const){
    if(!+count)continue
    const point=raw.match(extreme)
    if(!point||!Number.isFinite(+point[1])||(name==='最低'?+point[1]>=+lo:+point[1]<=+hi))return
    const idx=point[2].match(/\d+/g)?.map(Number)??[]
    if(idx.length!==dims.length||idx.some((n,i)=>n>=dims[i]))return
    const shown=Number(Number(point[1]).toPrecision(5))
    bounds.push(name+' '+(shown===+lo||shown===+hi?point[1]:shown)+(idx.length?'（索引 '+idx.join(', ')+'）':''))
  }
  const sideName=side==='unbound'?'':side+' 侧'
  const nu=view.startsWith('nu')||label.includes(' Nu ')
  const title=sideName+(nu?'换热关联式的': '')+quantities[quantity]
  const count=/^real-cell\(/.test(layout)?'单元':'采样值'
  const outside=+out?'超限'+count+' '+out+'/'+size+'（'+pct+'）':''
  const detail=[outside,...bounds,+bad?'非有限值峰值 '+bad+'/'+size:''].filter(Boolean).join('，')
  const reason=title+' 范围 '+Number(lo)+'–'+Number(hi)+(unit==='-'?'':' '+unit)+'。'+detail+'。'
  let advice='核对物性适用温度和入口条件，再计算。'
  if(+bad)advice='检查非有限值的来源，核对边界条件和物性。'
  else if(quantity==='Re'||quantity==='inlet u'){
    advice=+low&&+high?'检查'+sideName+'流速分布和端口宽度。':
      '可尝试'+(+low?'提高':'降低')+(sideName?' '+sideName:'')+'入口流速，再核查适用范围。'
  }else if(unit==='mm')advice='将'+quantities[quantity]+'调回拟合范围后重新核验。'
  return {reason,advice}
}

function describe(line:string):Summary|undefined{
  const record=line.match(range)
  if(record)return describeRange(record)
  const port=line.match(/^Fluid ([AB]) (inlet|outlet) covers only (\d+) cell\(s\) on ([xyz]) axis \(width ([\d.]+) mm\)\. < (\d+) can blur the BC; widen the pipe or increase N\4\.$/)
  if(port)return {
    reason:port[1]+' 侧'+(port[2]==='inlet'?'入口':'出口')+'在 '+port[4]+' 轴宽 '+port[5]+' mm，仅覆盖 '+port[3]+' 个单元，少于 '+port[6]+' 个。',
    advice:'加宽端口或增加 N'+port[4]+'，再核对边界分辨率。',
  }
  const prop=line.match(/^(\w+): T=\[(-?\d+\.\d+), (-?\d+\.\d+)\] K outside fitted range \[(-?\d+\.\d+), (-?\d+\.\d+)\] K — extrapolating\.$/)
  if(prop)return {
    reason:prop[1]+' 温度 '+prop[2]+'–'+prop[3]+' K 超出拟合范围 '+prop[4]+'–'+prop[5]+' K，已外推。',
    advice:'核对入口温度及物性模型的适用范围。',
  }
  if(line.startsWith('[D-F approximation] 1D isothermal air pressure model has no positive outlet pressure solution'))
    return {reason:'一维等温空气压降模型未得到正出口压力解，不能据此判定阻塞。',advice:'检查质量通量、通道长度和入口压力。'}
}

const blockers:Record<string,string>={
  model_scope:'算例超出模型适用域',convergence:'求解未收敛',physical:'物理核查未通过',
  metrics:'指标核查未通过',execution:'执行核查未通过',full_solve:'未完成完整求解',
}
export function summarize(lines:string[],reasons:string[]=[]):Summary{
  const cause=reasons.filter(r=>Object.hasOwn(blockers,r)).map(r=>blockers[r])
  if(cause.length)return {reason:cause.join('、')+'。',advice:reasons.includes('model_scope')?'核对模型支持的工质和端口布置。':'检查求解设置、边界与运行记录。'}
  const other=lines.filter(line=>!isNuRangeLine(line))
  // Keep the complete raw evidence available for mixed failures.
  if(other.length)lines=other
  const unique=new Set<string>()
  let first:Summary|undefined
  for(const line of lines){
    // Merge only equivalent raw and extrapolated Nu observations.
    const key=line.replace(/^\[(air |water |sco2 |co2 )?Nu (raw|extrap)\]/i,(_,fluid)=>'['+(fluid??'air ').toLowerCase()+'Nu]').replace('; view=nu_raw,','; view=nu,')
    if(unique.has(key))continue
    unique.add(key)
    first??=describe(line)
  }
  if(!first)return {reason:lines.length?'有 '+lines.length+' 条适用范围或诊断提示，请展开查看原始诊断。':'未提供原始诊断，请查看各项核查结果。',advice:''}
  return {...first,reason:first.reason+(unique.size>1?'另有 '+(unique.size-1)+' 项提示。':'')}
}

// Classify text only for the warning list. The archive supplies the gate decision.
export function isNuRangeLine(line:string){
  const m=line.match(range)
  if(!m||!['Re','Pr'].includes(m[2])||m[5]!=='-'||m[17]!=='0'||!describeRange(m))return false
  const label=m[1].match(/^\[(?:(?:air|water|sco2|co2) )?Nu (raw|extrap)\] \w+$/i)
  return !!label&&m[6]===(label[1].toLowerCase()==='raw'?'nu_raw':'nu')
}

export const nuNotice='桌面核查未计入 Nu 关联式范围，原始判定保留在计算记录中。'

export function displayGate<T extends boolean|null>(nuOnly:boolean,converged:boolean|null,physical:boolean|null,
    applicability:T,status:string,lines:string[]=[]){
  const omit=nuOnly===true&&converged===true&&physical===true&&applicability===false&&status==='rejected'
  return {
    status:omit?'eligible':status,
    applicability:omit?true:applicability,
    ok:omit||(status==='eligible'&&converged===true&&physical===true&&applicability===true),
    notice:omit?nuNotice:undefined,
    lines:omit?lines.filter(line=>!isNuRangeLine(line)):lines,
  }
}

export function fieldGate(f:import('./data').Field, warnings:{message:string}[]){
  return displayGate(f.nuOnlyApplicability,f.converged,f.requirements.physical,
    f.requirements.applicability,f.status,warnings.map(w=>w.message))
}
