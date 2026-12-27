import type {SurfaceGrid} from './Plan'

export function riskText(grid:SurfaceGrid,phase:number){
  const high=grid.mesh_risk?.high
  if(!high)return ''
  const count='高档 '+high.sample_points.toLocaleString('zh-CN')+' 个采样点'
  return count+(high.sample_exceeded?'，超过采样上限 '+high.sample_limit.toLocaleString('zh-CN'):
    phase===2&&high.high_density_solid?'，固体相可能超限':'')
}
export const tooLarge=(error?:string)=>!!error&&/\bmesh\.too_large\b/.test(error)
export function fallbackLevel(detail:number,error?:string,auto=false,fixed=false){
  if(!fixed&&tooLarge(error)&&detail>0&&(!auto||detail===2))return detail-1
}

const failures=new Map<string,string>()
export function meshFailure(key:string,message?:string|null){
  if(message===null)failures.delete(key)
  else if(tooLarge(message)){
    failures.set(key,message!)
    if(failures.size>32)failures.delete(failures.keys().next().value!)
  }
  return failures.get(key)
}
