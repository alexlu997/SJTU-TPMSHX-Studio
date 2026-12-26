import {span,weights,type Field} from './data'

// Keep only the visible XY plane when the volume leaves the group cache.
export function velocityPlane(f:Field,k:number,[u,v]:Float64Array[],reuse?:Float64Array[]){
  const [nx,ny,nz]=f.shape
  if(!nz)return [u,v]
  return [u,v].map((a,side)=>{
    const plane=reuse?.[side]?.length===nx*ny?reuse[side]:new Float64Array(nx*ny)
    for(let i=0;i<plane.length;i++)plane[i]=a[i*nz+k]
    return plane
  })
}

// Select actual centers near a regular CSS-pixel grid, even on split port cells.
function samples(axis:Float64Array,pixels:number,pitch:number){
  const length=span(axis),count=Math.max(1,Math.round(pixels/pitch)),points:{i:number;x:number}[]=[]
  let last=-Infinity
  for(let s=0;s<count;s++){
    const {lo,hi,t}=weights(axis,axis[0]+length*(s+.5)/count),i=t<=.5?lo:hi
    const x=((axis[i]+axis[i+1])*.5-axis[0])*pixels/length
    if(x-last<pitch*.6||x<11||pixels-x<11)continue
    points.push({i,x});last=x
  }
  return points
}
export function arrows(f:Field,[u,v]:Float64Array[],width:number,height:number,maxSpeed:number){
  const pitch=Math.max(46,width/20)
  const xs=samples(f.axes[0],width,pitch),ys=samples(f.axes[1],height,pitch),out=[]
  for(const {i,x} of xs)for(const {i:j,x:y} of ys){
    const index=i*f.shape[1]+j,mag=Math.hypot(u[index],v[index])
    if(mag<=1e-12*maxSpeed)continue
    out.push({x,y:height-y,dx:u[index]/mag,dy:-v[index]/mag,index})
  }
  return out
}
export function arrowLines(items:ReturnType<typeof arrows>){
  return items.map(({x,y,dx,dy})=>{
    const at=(a:number,b=0)=>`${(x+a*dx-b*dy).toFixed(2)} ${(y+a*dy+b*dx).toFixed(2)}`
    return `M${at(-9)}L${at(9)}M${at(3,-3)}L${at(9)} ${at(3,3)}`
  }).join('')
}
