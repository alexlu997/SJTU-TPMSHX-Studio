export const fieldCodes=['Ta','Tb','Ts'] as const

function centers(edges:Float64Array){
  const c=new Float64Array(edges.length-1)
  for(let i=0;i<c.length;i++){
    c[i]=.5*(edges[i]+edges[i+1])
    if(!Number.isFinite(c[i])||edges[i]>=edges[i+1]||i&&c[i]<=c[i-1])throw Error('网格中心坐标无效')
  }
  return c
}

// Find the right insertion point, clamped to [1,n-1].
function lower(c:Float64Array,x:number,w:Float64Array,i:number){
  if(c.length===1)return 0
  let lo=0,hi=c.length-1
  x=Math.max(c[0],Math.min(c[hi],x))
  while(hi-lo>1){
    const mid=(lo+hi)>>>1
    if(c[mid]<=x)lo=mid;else hi=mid
  }
  w[i]=(x-c[lo])/(c[hi]-c[lo])
  return lo
}

export function buildProjectionPlan(edges:Float64Array[],positions:Float32Array){
  const n=positions.length/3
  if(edges.length!==3||edges.some(e=>e.length<2)||!Number.isInteger(n)||n>2_500_000)throw Error('三维投影尺寸无效')
  const cells=edges.reduce((n,e)=>n*(e.length-1),1)
  if(cells>0x80000000)throw Error('三维投影索引越界')
  const [cx,cy,cz]=edges.map(centers),ny=cy.length,nz=cz.length
  const dx=cx.length>1?ny*nz:0,dy=ny>1?nz:0,dz=nz>1?1:0
  const base=new Int32Array(n),wx=new Float64Array(n),wy=new Float64Array(n),wz=new Float64Array(n)
  for(let i=0;i<n;i++){
    const x=lower(cx,positions[3*i],wx,i),y=lower(cy,positions[3*i+1],wy,i),z=lower(cz,positions[3*i+2],wz,i)
    base[i]=(x*ny+y)*nz+z
  }
  return {base,wx,wy,wz,dx,dy,dz,cells,bytes:base.byteLength+wx.byteLength+wy.byteLength+wz.byteLength}
}
type Projection=ReturnType<typeof buildProjectionPlan>

// Match the NumPy reduction order. Round only the final difference to float32.
export function projectCellField(plan:Projection,v:Float64Array,out:Float32Array,origin:number){
  const {base,wx,wy,wz,dx,dy,dz}=plan
  if(v.length!==plan.cells||out.length!==base.length||!Number.isFinite(origin))throw Error('投影场尺寸或原点无效')
  for(let i=0;i<base.length;i++){
    const x=wx[i],y=wy[i],z=wz[i]
    const a=base[i],b=a+dy,c=a+dx,d=c+dy
    const c00=v[a]*(1-z)+v[a+dz]*z,c01=v[b]*(1-z)+v[b+dz]*z
    const c10=v[c]*(1-z)+v[c+dz]*z,c11=v[d]*(1-z)+v[d+dz]*z
    const c0=c00*(1-y)+c01*y,c1=c10*(1-y)+c11*y
    out[i]=c0*(1-x)+c1*x-origin
  }
  return out
}

// A Worker owns one immutable result grid. A new position buffer gets a new key.
export class ProjectionCache{
  private entries=new Map<number,Projection>()
  private bytes=0
  get keys(){return [...this.entries.keys()]}
  get byteLength(){return this.bytes}
  delete(key:number){
    const plan=this.entries.get(key)
    if(!plan)return false
    this.bytes-=plan.bytes
    this.entries.delete(key)
    return true
  }
  retain(keep:Iterable<number>){
    const allowed=new Set(keep)
    for(const [key,plan] of this.entries){
      if(!allowed.has(key)){
        this.bytes-=plan.bytes
        this.entries.delete(key)
      }
    }
  }
  clear(){
    this.entries.clear()
    this.bytes=0
  }
  get(key:number,edges?:Float64Array[],positions?:Float32Array){
    const hit=this.entries.get(key)
    if(hit){
      this.entries.delete(key);this.entries.set(key,hit)
      return hit
    }
    if(!edges||!positions)throw Error('缺少晶格投影坐标')
    const bytes=positions.length/3*28
    while(this.entries.size&&(this.entries.size>=3||this.bytes+bytes>68*1024*1024)){
      const [oldest,plan]=this.entries.entries().next().value!
      this.bytes-=plan.bytes;this.entries.delete(oldest)
    }
    const plan=buildProjectionPlan(edges,positions)
    this.entries.set(key,plan);this.bytes+=plan.bytes
    return plan
  }
}

// Keep the synchronous sampler for direct consumers. Do not retain the wire buffer.
const directCache=new ProjectionCache()
const meshes=new WeakMap<Float32Array,WeakMap<Float64Array[],number>>()
let serial=0
export function clearDirectProjectionCache(){directCache.clear()}
export function trilinearSampleCellField(values:Float64Array,edges:Float64Array[],positions:Float32Array,
  out:Float32Array=new Float32Array(positions.length/3),origin=0){
  let grids=meshes.get(positions)
  if(!grids){grids=new WeakMap();meshes.set(positions,grids)}
  let identity=grids.get(edges)
  if(identity===undefined){identity=++serial;grids.set(edges,identity)}
  return projectCellField(directCache.get(identity,edges,positions),values,out,origin)
}

export type ProjectionRequest={
  mesh:number;field:number;origin:number;positions?:Float32Array;edges?:Float64Array[]
  values?:Float64Array;out?:Float32Array<ArrayBuffer>
}
export type ProjectionMessage=ProjectionRequest|{retain:number[]}
export type ProjectionResult={
  meshes:number[];fields:number[];out:Float32Array<ArrayBuffer>;planMs:number;projectMs:number
}
