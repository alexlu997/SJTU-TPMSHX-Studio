import {colorIndex,extent,type Limits} from './colormaps'
import {weights,span,type Field} from './data'
import {fieldCodes} from './recolor'

export const quantities={temperature:'温度',pressure:'压力',speed:'速度'}
export type Quantity=keyof typeof quantities
export type Group=Exclude<Quantity,'temperature'>|'velocity_A'|'velocity_B'
export type Scalars=Pick<Field,'values'|'ranges'|'limits'>&{fields?:readonly string[]}
export const codes={temperature:fieldCodes,pressure:['P_report_A','P_report_B'],speed:['vmag_A','vmag_B']}
export const units={temperature:'K',pressure:'kPa',speed:'m/s'}
export const displayed=(q:Quantity,v:number)=>q==='pressure'?v/1000:v

// Cache rounded cell edges eagerly and construct bilinear weights lazily only when smooth mode runs.
export function rasterPlan(f:Field,w:number,h:number){
  const [x,y]=f.axes,L=span(x),H=span(y),nz=f.shape[2]??1,stride=f.shape[1]*nz
  const ux=x.map(v=>Math.round((v-x[0])/L*w)),uy=y.map(v=>Math.round((1-(v-y[0])/H)*h))
  let interp:{
    xxLo:Int32Array;xxHi:Int32Array;xxT:Float64Array
    yyLo:Int32Array;yyHi:Int32Array;yyT:Float64Array
    rows:[Float64Array,Float64Array]
  }|undefined
  function smooth(k:number,a:Float64Array,limits:Limits,lut:Uint32Array,pixels:Uint32Array){
    if(!interp){
      const xxLo=new Int32Array(w),xxHi=new Int32Array(w),xxT=new Float64Array(w)
      for(let i=0;i<w;i++){
        const p=weights(x,x[0]+L*(i+.5)/w)
        xxLo[i]=p.lo*stride; xxHi[i]=p.hi*stride; xxT[i]=p.t
      }
      const yyLo=new Int32Array(h),yyHi=new Int32Array(h),yyT=new Float64Array(h)
      for(let j=0;j<h;j++){
        const p=weights(y,y[0]+H*(1-(j+.5)/h))
        yyLo[j]=p.lo; yyHi[j]=p.hi; yyT[j]=p.t
      }
      interp={xxLo,xxHi,xxT,yyLo,yyHi,yyT,rows:[new Float64Array(w),new Float64Array(w)]}
    }
    const {xxLo,xxHi,xxT,yyLo,yyHi,yyT,rows}=interp
    const keys=[-1,-1]
    function row(j:number){
      const slot=j&1,out=rows[slot]
      if(keys[slot]!==j){
        keys[slot]=j
        const base=j*nz+k
        for(let i=0;i<w;i++){
          const t=xxT[i]
          out[i]=a[base+xxLo[i]]*(1-t)+a[base+xxHi[i]]*t
        }
      }
      return out
    }
    const loLim=limits[0],hiLim=limits[1],constant=hiLim===loLim,spanLim=hiLim-loLim
    const flatColor=constant?lut[128]:0
    let offset=0
    for(let j=0;j<h;j++){
      const lower=row(yyLo[j]),upper=row(yyHi[j]),t=yyT[j],om=1-t
      if(constant){
        pixels.fill(flatColor,offset,offset+w)
        offset+=w
      }else{
        for(let i=0;i<w;i++){
          const v=lower[i]*om+upper[i]*t
          const norm=(v-loLim)/spanLim
          const c=norm<=0?0:norm>=1?255:Math.round(255*norm)
          pixels[offset++]=lut[c]
        }
      }
    }
  }
  return {smooth,ux,uy,get hasSmooth(){return !!interp}}
}

// Round each physical edge once. Copy the first pixel row of each cell strip.
export function rasterCells(f:Field,k:number,values:Float64Array,limits:Limits,lut:Uint32Array,
  pixels:Uint32Array,w:number,h:number,plan=rasterPlan(f,w,h)){
  const {ux,uy}=plan,nx=f.shape[0],ny=f.shape[1],nz=f.shape[2]??1,stride=ny*nz,zOff=f.shape.length===2?0:k
  for(let j=0;j<ny;j++){
    const start=uy[j+1]*w,end=uy[j]*w
    if(start===end)continue
    const rowBase=j*nz+zOff
    for(let i=0;i<nx;i++){
      pixels.fill(lut[colorIndex(values[i*stride+rowBase],limits)],start+ux[i],start+ux[i+1])
    }
    for(let offset=start+w;offset<end;offset+=w)pixels.copyWithin(offset,start,start+w)
  }
}
export function tickLabels(q:Quantity,[lo,hi]:Limits,steps:number){
  const labels=Array.from({length:steps+1},(_,i)=>displayed(q,steps?hi-(hi-lo)*i/steps:lo))
  for(let digits=q==='temperature'?1:2;digits<=12;digits++){
    const ticks=labels.map(v=>v.toFixed(digits))
    if(new Set(ticks).size===ticks.length)return ticks
  }
  return [...new Set(labels.map(String))]
}
export type Descriptor={format:string;job_id:string;result_id:string;group:Group;resource_id:string;cell_shape:number[];
  byte_length:number;edges:{axis:string;offset_bytes:number}[];fields:{name:string;offset_bytes:number;provenance:string}[]}

// Rust validates record types and payloads. Bind the block to this exact temperature grid as well.
export function unpackGroup(f:Field,group:Group,d:Descriptor,raw:ArrayBuffer){
  const n=f.shape.reduce((a,b)=>a*b,1),dim=f.shape.length
  const names=group==='pressure'||group==='speed'?codes[group]:['uc','vc','wc'].slice(0,dim).map(c=>c+group.at(-1))
  const bad=()=>{throw Error('物理场与当前结果网格不匹配')}
  if(d.format!=='tm1.field-block/1'||d.job_id!==f.job_id||d.result_id!==f.result_id||d.group!==group||
    d.cell_shape.length!==dim||!f.shape.every((v,i)=>d.cell_shape[i]===v)||d.edges.length!==dim||
    !(raw instanceof ArrayBuffer)||d.byte_length!==raw.byteLength||d.fields.length!==names.length)bad()
  let offset=0
  const bytes=new Uint8Array(raw)
  for(const [i,a] of f.axes.entries()){
    if(d.edges[i].axis!=='xyz'[i]||d.edges[i].offset_bytes!==offset)bad()
    const expected=new Uint8Array(a.buffer,a.byteOffset,a.byteLength)
    for(let j=0;j<expected.length;j++)if(bytes[offset+j]!==expected[j])bad()
    offset+=expected.length
  }
  if(offset+8*n*names.length!==bytes.length)bad()
  const values=names.map((name,i)=>{
    const at=offset+8*i*n
    if(d.fields[i].name!==name||d.fields[i].offset_bytes!==at)bad()
    return new Float64Array(raw,at,n)
  })
  return {values,provenance:d.fields.map(r=>r.provenance)}
}
export function scalarPair(block:ReturnType<typeof unpackGroup>){
  const ranges=block.values.map(extent)
  const limits:Limits=[Math.min(...ranges.map(r=>r[0])),Math.max(...ranges.map(r=>r[1]))]
  return {...block,ranges,limits}
}
