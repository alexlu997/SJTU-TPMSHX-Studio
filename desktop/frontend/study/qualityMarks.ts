import type {Port,Quality,Vec} from './types'

export type QualityMark={id:string;label:string;xyz_mm:Vec;color:string;pair?:boolean}
export type SectionRequest={ticket:number;axis:number;xyz_mm:Vec;source_sha256:string}
export type CachedQuality={qc:Quality;ports:Port[];domain_mm:Vec;config_sha256:string;phase_plan_sha256:string;qc_sha256:string;
  depth_source:string;source_sha256:string;result_sha256:string|null;metrics_sha256:string|null}

const checks:Record<string,string>={condition:'条件数',determinant:'雅可比行列式',period_error:'周期误差',rotation_deg:'旋转角',row_cosine:'梯度夹角余弦'}
export function qualityMarks(q:Quality,domain:Vec,ports:Port[]){
  const out:QualityMark[]=[]
  const valid=(xyz?:Vec):xyz is Vec=>Array.isArray(xyz)&&xyz.length===3&&xyz.every((v,i)=>Number.isFinite(v)&&v>=0&&v<=domain[i])
  function add(id:string,label:string,xyz?:Vec,color='#b32d43',pair=false){
    if(valid(xyz))out.push({id,label,xyz_mm:xyz,color,pair})
  }
  add('worst','壁厚偏差最大',q.wall?.worst_xyz_mm)
  add('thin','最薄处',q.wall?.min_normal_xyz_mm)
  const pair=q.wall?.clearance_pair_mm
  if(pair?.length===2&&pair.every(valid))pair.forEach((p,i)=>add('clearance'+i,'净距端点 '+(i+1),p,'#9c3c87',true))
  for(const [key,c] of Object.entries(q.distortion?.checks??{})){
    add('distortion-'+key,checks[key]??key,c.worst_xyz_mm,c.state==='pass'?'#156a61':c.state==='fail'?'#b32d43':'#915205')
  }
  for(const o of q.continuous_topology?.openings??[]){
    const port=ports[o.port_index]
    if(!port||o.side!==port.side||!valid(o.xyz_mm))continue
    const axis='xyz'.indexOf(port.face[0]),face=port.face.endsWith('max')?domain[axis]:0
    if(axis<0||Math.abs(o.xyz_mm[axis]-face)>1e-8)continue
    if(!port.ranges_mm.every(([a,b],i)=>i===axis||o.xyz_mm[i]>=a-1e-8&&o.xyz_mm[i]<=b+1e-8))continue
    add('opening-'+o.port_index,'开口 '+(o.port_index+1)+' 见证',o.xyz_mm,'#06649a')
  }
  for(const [n,phases] of Object.entries(q.components??{})){
    for(const [phase,part] of Object.entries(phases)){
      for(const fragment of part.fragments??[]){
        const id=[n,phase,fragment.first].join('-'),name=n+' 邻域 '+phase+' 相 #'+fragment.first
        add(id+'-first',name+' · 首体素',fragment.first_xyz_mm,'#915205')
        const box=fragment.bbox_mm
        if(box?.length===2&&box.every(valid)&&box[0].every((v,i)=>v<=box[1][i])){
          add(id+'-box',name+' · 包围盒中心',box[0].map((v,i)=>(v+box[1][i])/2) as Vec,'#915205')
        }
      }
    }
  }
  return out
}

export function localPoint(xyz:Vec):Vec{return xyz.map(v=>v*1e-3) as Vec}
export function retained(p:Vec,clip:{x:number;y:number;z:number;w:number}){
  return Math.fround(p[0]*clip.x+p[1]*clip.y+p[2]*clip.z)+Math.fround(clip.w)>=0
}
export function sectionFraction(axis:number,xyz:Vec,domain:number[]){
  return Math.max(0,Math.min(1,xyz[axis]*1e-3/domain[axis]))
}
