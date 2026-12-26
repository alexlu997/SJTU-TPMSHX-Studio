import {span,phases,center,type Field} from './data'
import {tables,type Limits,type ColorMap} from './colormaps'
import {tickLabels,quantities,rasterCells,rasterPlan,units,type Quantity,type Scalars} from './scalars'

export type Capture={current:(()=>HTMLCanvasElement)|null}
const surfaces=new WeakMap<CanvasRenderingContext2D,{
  x:Float64Array;y:Float64Array;nz?:number;w:number;h:number;image:ImageData;pixels:Uint32Array;plan:ReturnType<typeof rasterPlan>
}>()
const colors=Object.fromEntries(Object.entries(tables).map(([key,t])=>[key,new Uint32Array(t.bytes.buffer)]))
export function raster(ctx:CanvasRenderingContext2D,f:Field,p:number,k:number,scalar:Scalars,
  smooth:boolean,map:ColorMap,limits:Limits,w:number,h:number,left=0,top=0){
  let cache=surfaces.get(ctx)
  const [x,y]=f.axes,nz=f.shape[2]
  if(!cache||cache.x!==x||cache.y!==y||cache.nz!==nz||cache.w!==w||cache.h!==h){
    const image=ctx.createImageData(w,h)
    cache={x,y,nz,w,h,image,pixels:new Uint32Array(image.data.buffer),plan:rasterPlan(f,w,h)}
    surfaces.set(ctx,cache)
  }
  const {image,pixels,plan}=cache,lut=colors[map]
  if(smooth)plan.smooth(k,scalar.values[p],limits,lut,pixels)
  else rasterCells(f,k,scalar.values[p],limits,lut,pixels,w,h,plan)
  ctx.putImageData(image,left,top)
}

export function bars(f:Field,k:number){
  const [x,y,z]=f.axes
  return f.grid.ports.flatMap(({face,physical_opening:{ranges_m:r},side,role})=>{
    const depth=z?center(z,k)/1000:0
    if(face.startsWith('z')||(r.z&&(depth<r.z[0]||depth>r.z[1])))return []
    const vertical=face.startsWith('x'),axis=vertical?y:x,range=vertical?r.y:r.x
    const start=(vertical?axis[axis.length-1]-range[1]:range[0]-axis[0])/span(axis)
    return [{vertical,start,length:(range[1]-range[0])/span(axis),face,side,role}]
  })
}

function paper(w:number,h:number,title:string){
  const canvas=document.createElement('canvas')
  canvas.width=w;canvas.height=h
  const c=canvas.getContext('2d')!
  c.fillStyle='#ffffff';c.fillRect(0,0,w,h)
  c.fillStyle='#142033';c.font='600 21px "Microsoft YaHei UI"'
  c.fillText(title,26,36,w-162)
  c.font='16px "Microsoft YaHei UI"'
  return c
}
type Palette={quantity:Quantity;map:ColorMap;independent:boolean}
export function legendStops(quantity:Quantity,range:Limits){
  return tickLabels(quantity,range,range[0]===range[1]?0:4)
}
function legend(c:CanvasRenderingContext2D,x:number,y:number,h:number,{quantity:q,map,independent}:Palette,limits:Limits){
  const ticks=legendStops(q,limits),colors=tables[map].css
  c.save()
  c.fillStyle='#142033'
  c.fillText((independent?'独立':'统一')+' / '+units[q],x,y-20)
  for(let i=0;i<h;i++){
    c.fillStyle=colors[ticks.length===1?128:Math.round((1-i/(h-1))*255)]
    c.fillRect(x,y+i,19,1)
  }
  c.fillStyle='#142033'
  ticks.forEach((t,i)=>c.fillText(t,x+28,y+5+(ticks.length===1?h/2:h*i/(ticks.length-1)),130))
  c.restore()
}
export function sliceImage(f:Field,scalar:Scalars,sel:number,k:number,smooth:boolean,colors:Palette,
  ports:boolean,arrows?:Map<number,{lines:string;width:number}>){
  const [x,y,z]=f.axes,ratio=span(x)/span(y)
  const panels=sel<0?scalar.values.map((_,i)=>i):[sel]
  const n=panels.length,hh=Math.floor(Math.min(3000/n,1200/ratio)),ww=Math.round(hh*ratio)
  if(hh<1||ww<1)throw Error('请调整视图比例后导出')
  const step=Math.max(hh,162)+112,left=104
  const c=paper(Math.max(780,ww+330),n*step+62,
    f.topology+'  ·  '+f.shape.join('×')+'  ·  '+quantities[colors.quantity]+'  ·  '+colors.map+'  ·  '+(smooth?'连续插值':'原始单元')+
    (z?'  ·  z = '+Number(center(z,k).toPrecision(6))+' mm':'')+(arrows?'  ·  面内矢量 (u, v)':''))
  panels.forEach((p,i)=>{
    const top=105+i*step
    const limits=colors.independent?scalar.ranges[p]:scalar.limits
    c.fillText(phases[p],left,top-20)
    raster(c,f,p,k,scalar,smooth,colors.map,limits,ww,hh,left,top)
    if(ports)for(const b of bars(f,k)){
      c.fillStyle=b.side==='A'?'#d9531e':'#0b91d2'
      if(b.vertical)c.fillRect(left+(b.face==='x_min'?-9:ww+3),top+b.start*hh,6,hh*b.length)
      else c.fillRect(left+b.start*ww,top+(b.face==='y_max'?-9:hh+3),ww*b.length,6)
    }
    if(arrows){
      const v=arrows.get(p)
      if(!v?.width)throw Error('速度分量尚未就绪，请稍后重试')
      c.save();c.translate(left,top);c.scale(ww/v.width,ww/v.width)
      const path=new Path2D(v.lines)
      c.lineWidth=2.6;c.strokeStyle='#ffffff';c.stroke(path)
      c.lineWidth=1.2;c.strokeStyle='#142033';c.stroke(path)
      c.restore()
    }
    c.fillStyle='#142033'
    for(const horizontal of [true,false]){
      const a=horizontal?x:y,size=horizontal?ww:hh,parts=Math.min(4,Math.floor(size/104))
      c.save()
      c.textAlign=horizontal?'center':'right'
      for(let j=0;j<=parts;j++){
        const t=parts?j/parts:.5
        c.fillText(String(+(1000*(a[0]+span(a)*t)).toFixed(3)),horizontal?left+ww*t:left-16,
          top+(horizontal?hh+29:hh*(1-t)+5),78)
      }
      c.restore()
    }
    c.fillText('y / mm',22,top-20)
    c.fillText('x / mm',left+ww+40,top+hh+29)
    if(colors.independent||i===0)legend(c,left+ww+48,top,Math.max(hh,150),colors,limits)
  })
  return c.canvas
}

export function frameImage(scene:HTMLCanvasElement,title:string,colors:Palette,limits:Limits){
  const c=paper(Math.max(780,scene.width+215),Math.max(360,scene.height+86),title+' · '+colors.map)
  c.drawImage(scene,18,56)
  legend(c,scene.width+52,96,c.canvas.height-140,colors,limits)
  return c.canvas
}
export function png(canvas:HTMLCanvasElement,number:number,figure?:number){
  const c=canvas.getContext('2d')!
  c.fillStyle='#142033'
  c.textAlign='right'
  c.fillText('运行 #'+number+(figure?' · 图 '+figure:''),canvas.width-24,36,figure?158:104)
  // Keep three report images inside the 32 MiB decoded image limit.
  if(figure&&canvas.width*canvas.height>2600000){
    const s=Math.sqrt(2600000/(canvas.width*canvas.height))
    const scaled=document.createElement('canvas')
    scaled.width=Math.floor(canvas.width*s);scaled.height=Math.floor(canvas.height*s)
    scaled.getContext('2d')!.drawImage(canvas,0,0,scaled.width,scaled.height)
    canvas.width=canvas.height=0;canvas=scaled
  }
  return new Promise<Blob>((ok,fail)=>canvas.toBlob(blob=>{
    canvas.width=canvas.height=0
    if(!blob||blob.size>16*1024*1024)fail(Error('图像无法编码或超出 16 MiB'))
    else ok(blob)
  },'image/png'))
}
