import {idx,span,weights,type Field} from './data'

// Select actual centers near a regular CSS-pixel grid, even on split port cells.
function samples(axis:Float64Array,pixels:number){
  const length=span(axis),count=Math.max(1,Math.floor(pixels/27)),points:{i:number;x:number}[]=[]
  let last=-Infinity
  for(let s=0;s<count;s++){
    const {lo,hi,t}=weights(axis,axis[0]+length*(s+.5)/count),i=t<=.5?lo:hi
    const x=((axis[i]+axis[i+1])*.5-axis[0])*pixels/length
    if(x-last<22||x<8||pixels-x<8)continue
    points.push({i,x});last=x
  }
  return points
}
export function arrows(f:Field,k:number,[u,v]:Float64Array[],width:number,height:number,maxSpeed:number){
  const xs=samples(f.axes[0],width),ys=samples(f.axes[1],height),out=[]
  for(const {i,x} of xs)for(const {i:j,x:y} of ys){
    const index=idx(f,[i,j,k]),mag=Math.hypot(u[index],v[index])
    if(mag<=1e-12*maxSpeed)continue
    out.push({x,y:height-y,dx:u[index]/mag,dy:-v[index]/mag,index})
  }
  return out
}
export function arrowLines(items:ReturnType<typeof arrows>){
  return items.map(({x,y,dx,dy})=>{
    const at=(a:number,b=0)=>`${(x+a*dx-b*dy).toFixed(2)} ${(y+a*dy+b*dx).toFixed(2)}`
    return `M${at(-6)}L${at(6)}M${at(2,-3)}L${at(6)} ${at(2,3)}`
  }).join('')
}
