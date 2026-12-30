import {picker} from './picker'
import {leaders} from './leaders'
import {localPoint,retained,type QualityMark} from './study/qualityMarks'
import type {Vec} from './study/types'
import {Lease} from './report/figureCache'
import * as T from 'three'
import {OrbitControls} from 'three/examples/jsm/controls/OrbitControls.js'
import type {Case,Field} from './data'
import type {SurfaceGrid} from './Plan'
import {testing,transfers} from './mesh'
import {benchmark} from './bridge'
import {observeSize,relative} from './dpi'
import {gizmo,guides,portLeaders,type AxisView} from './guides'
import {contactShadow,visibleHit} from './geometry'

const lease=new Lease()
const canvas=document.createElement('canvas')
let renderer:T.WebGLRenderer|undefined
canvas.addEventListener('webglcontextlost',e=>{
  e.preventDefault()
  renderer?.dispose()
  renderer=undefined
})
canvas.addEventListener('webglcontextrestored',()=>window.dispatchEvent(new Event('tm1-restore')))
function sharedRenderer(f?:Field){
  // WebGL 2 supports uint32 element indices and nearest R32F texture sampling.
  // Check the device limits before allocating the result texture.
  const context=canvas.getContext('webgl2',{antialias:true,alpha:true})
  if(!context||context.isContextLost())return
  const size=context.getParameter(context.MAX_TEXTURE_SIZE)
  if(context.getParameter(context.MAX_ELEMENT_INDEX)<2_499_999||context.getParameter(context.MAX_TEXTURE_IMAGE_UNITS)<2||
    f&&(size<2048||2048*size<f.values[0].length+f.axes.reduce((sum,a)=>sum+a.length,0)))return
  if(renderer)return renderer
  renderer=new T.WebGLRenderer({canvas,context,alpha:true,antialias:true})
  return renderer
}
window.addEventListener('pagehide',()=>{renderer?.dispose();renderer?.forceContextLoss();renderer=undefined})
// Keep the same azimuth at both poles and look across the pores on reset.
const directions={
  '+X':[1,0,0],'-X':[-1,0,0],'+Y':[0,1,0],'-Y':[0,-1,0],'+Z':[0,-1e-6,1],'-Z':[0,-1e-6,-1],
  iso:[1,-1,1],reset:[.57,-1,.97],
}

function pixels(r:T.WebGLRenderer){
  const gl=r.getContext(),w=gl.drawingBufferWidth,h=gl.drawingBufferHeight
  const bytes=new Uint8Array(w*h*4)
  gl.readPixels(0,0,w,h,gl.RGBA,gl.UNSIGNED_BYTE,bytes)
  let occupied=0,hash=0,nearest=Infinity,x=0,y=0
  for(let j=0;j<h;j++)for(let i=0;i<w;i++){
    const index=4*(j*w+i)
    if(bytes[index+3]<250)continue
    occupied++
    hash=Math.imul(hash^index^bytes[index]<<16^bytes[index+1]<<8^bytes[index+2],16777619)>>>0
    const distance=(i-.47*w)**2+(j-.53*h)**2
    if(distance<nearest&&i>3&&i<w-4&&j>3&&j<h-4&&[-3,3,-3*w,3*w].every(k=>bytes[index+4*k+3]===255)){
      nearest=distance;x=(i+.5)/w;y=1-(j+.5)/h
    }
  }
  return {occupied,hash,x,y,geometries:r.info.memory.geometries,textures:r.info.memory.textures,transfers:{...transfers}}
}
declare global {interface Window {tm1Rotate?:()=>number;tm1Pixels?:()=>ReturnType<typeof pixels>;tm1GPU?:()=>{geometries:number;textures:number}}}

export type Pose={axis?:number;fraction?:number;position?:number[];zoom?:number}
export function viewport(target:HTMLDivElement,grid:SurfaceGrid,onHit:(hit?:T.Intersection)=>void,onLost:()=>void,f?:Field,setup?:Case,initial?:"iso"|"reset",remember?:Pose){
  const r=sharedRenderer(f)
  if(!r||r.getContext().isContextLost())return
  const owner=target.closest('[data-lease]')?.getAttribute('data-lease')||'workbench'
  const ticket=lease.acquire(owner)
  canvas.dataset.owner=owner;canvas.dataset.epoch=String(ticket.epoch)
  target.prepend(canvas)
  const scene=new T.Scene(),root=new T.Group(),data=new T.Group(),camera=new T.OrthographicCamera()
  const diag=Math.hypot(...grid.domain_m),helpers=guides(grid)
  const clip=new T.Vector4(0,0,0,1),shadow=contactShadow(grid.domain_m,clip)
  const axes=gizmo(target.parentElement!.querySelector<HTMLElement>('.gizmo-dial')!,orient)
  root.position.fromArray(grid.domain_m).multiplyScalar(-.5)
  const labels=portLeaders(helpers,root.position,f,setup)
  root.add(data,helpers.lines,shadow);scene.add(root,camera)
  if(labels.guide)target.append(labels.guide)
  target.append(labels.svg)
  camera.up.set(0,0,1);camera.near=.01*diag;camera.far=6*diag
  const controls=new OrbitControls(camera,canvas)
  controls.enablePan=false;controls.minZoom=.4;controls.maxZoom=8
  const defects=new T.Group()
  defects.layers.set(1);camera.layers.enable(1);root.add(defects)
  const ns='http://www.w3.org/2000/svg'
  const annotations=document.createElementNS(ns,'svg')
  annotations.setAttribute('class','port-leaders')
  annotations.setAttribute('aria-label','几何质检定位')
  let drawQuality:((ctx?:CanvasRenderingContext2D)=>void)|undefined
  function markers(marks?:QualityMark[],locate?:(xyz:Vec)=>void){
    for(const item of defects.children as (T.Points|T.Line)[]){
      item.geometry.dispose()
      ;(item.material as T.Material).dispose()
    }
    defects.clear();annotations.remove();annotations.replaceChildren();drawQuality=undefined
    if(!marks?.length){schedule();return}
    target.append(annotations)
    const vertices=marks.map(m=>new T.Vector3(...localPoint(m.xyz_mm)))
    const geometry=new T.BufferGeometry().setFromPoints(vertices)
    geometry.setAttribute('color',new T.Float32BufferAttribute(marks.flatMap(m=>new T.Color(m.color).toArray()),3))
    const parameters={
      uniforms:{uClip:{value:clip}},vertexColors:true,depthTest:true,depthWrite:false,
      vertexShader:`varying vec3 pos, tint;
        void main(){pos=position;tint=color;gl_PointSize=9.;
          gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
      fragmentShader:`uniform vec4 uClip;varying vec3 pos, tint;
        void main(){
          if(dot(pos,uClip.xyz)+uClip.w<0.)discard;
          #ifdef DOT
          if(length(gl_PointCoord-.5)>.5)discard;
          #endif
          gl_FragColor=vec4(tint,1.);
          #include <colorspace_fragment>
        }`
    }
    const dots=new T.Points(geometry,new T.ShaderMaterial({...parameters,defines:{DOT:1}}))
    dots.layers.set(1);dots.renderOrder=2;defects.add(dots)
    const pair=marks.filter(m=>m.pair)
    if(pair.length===2){
      const g=new T.BufferGeometry().setFromPoints(pair.map(m=>new T.Vector3(...localPoint(m.xyz_mm))))
      g.setAttribute('color',new T.Float32BufferAttribute(pair.flatMap(m=>new T.Color(m.color).toArray()),3))
      const segment=new T.Line(g,new T.ShaderMaterial(parameters))
      segment.layers.set(1);segment.renderOrder=2;defects.add(segment)
    }
    // Keep the overlay bounded. The coordinate list exposes every point.
    const callouts=marks.slice(0,12).map((m,i)=>{
      const g=document.createElementNS(ns,'g'),line=document.createElementNS(ns,'polyline')
      const text=document.createElementNS(ns,'text'),ring=document.createElementNS(ns,'circle')
      g.dataset.qc=m.id;g.style.color=m.color
      text.textContent=m.label;text.style.fill=m.color;text.style.font='600 12px "Microsoft YaHei UI"'
      text.style.stroke='white';text.style.strokeWidth='3';text.style.paintOrder='stroke'
      text.style.pointerEvents='auto';text.style.cursor='pointer'
      text.setAttribute('role','button');text.setAttribute('tabindex','0')
      text.addEventListener('click',()=>locate?.(m.xyz_mm))
      text.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();locate?.(m.xyz_mm)}})
      ring.setAttribute('r','5');ring.setAttribute('fill','none')
      for(const el of [line,ring]){el.setAttribute('stroke',m.color);el.setAttribute('fill','none')}
      g.append(line,ring,text);annotations.append(g)
      return {g,text,line,ring,m,world:vertices[i].clone().add(root.position),width:text.getComputedTextLength()}
    })
    const corners=helpers.corners.map(p=>p.clone().add(root.position))
    drawQuality=ctx=>{
      const occupied=reserved.slice()
      const box=target.getBoundingClientRect()
      for(const el of labels.svg.querySelectorAll('g:not([hidden]) text')){
        const rect=el.getBoundingClientRect()
        occupied.push([rect.left-box.left,rect.top-box.top,rect.right-box.left,rect.bottom-box.top])
      }
      const visible=callouts.filter(({g,m})=>{
        const keep=retained(localPoint(m.xyz_mm),clip)
        g.toggleAttribute('hidden',!keep);return keep
      })
      const anchors=visible.map(({world,width})=>{
        const [x,y]=project(world)
        return {x,y,width,dx:x-w/2,dy:y-h/2,inlet:false}
      })
      const slots=leaders(anchors,w,h,corners.map(project),occupied)
      visible.forEach(({text,line,ring,m},i)=>{
        const slot=slots[i],{x,y}=anchors[i]
        ring.setAttribute('cx',String(x));ring.setAttribute('cy',String(y))
        text.toggleAttribute('hidden',!slot);line.toggleAttribute('hidden',!slot)
        if(ctx){
          ctx.strokeStyle=m.color;ctx.beginPath();ctx.arc(x,y,5,0,Math.PI*2);ctx.stroke()
        }
        if(!slot)return
        const {k,e,tx,align}=slot
        line.setAttribute('points',x+','+y+' '+k+' '+e)
        text.setAttribute('text-anchor',align);text.setAttribute('x',String(tx));text.setAttribute('y',String(k[1]+4))
        if(ctx){
          ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(k[0],k[1]);ctx.lineTo(e[0],e[1]);ctx.stroke()
          ctx.fillStyle=m.color;ctx.textAlign=align;ctx.font='600 12px "Microsoft YaHei UI"';ctx.fillText(m.label,tx,k[1]+4)
        }
      })
    }
    schedule()
  }
  let showPorts=true,w=0,h=0
  const marker=document.createElement('i');marker.className='probe';marker.hidden=true;target.appendChild(marker)
  let point:T.Vector3|undefined
  function project(p:T.Vector3){
    const v=p.clone().project(camera)
    return [(v.x+1)*w/2,(1-v.y)*h/2]
  }
  // Cache the floating controls in canvas CSS pixels, outside the rotation loop.
  let reserved:number[][]=[]
  let pending:number|undefined
  function schedule(){
    if(pending===undefined&&ticket.live())pending=requestAnimationFrame(render)
  }
  function render(){
    if(pending!==undefined){cancelAnimationFrame(pending);pending=undefined}
    if(!ticket.live()||r!==renderer)return false
    // Sync viewport geometry before drawing if siblings resized the frame ahead of ResizeObserver.
    if(target.clientWidth!==w||target.clientHeight!==h){if(!syncSize())return false}
    if(!w||!h)return false
    shadow.visible=data.children.length>0
    r!.render(scene,camera)
    axes.draw(camera)
    labels.draw(showPorts,camera,project,w,h,reserved)
    drawQuality?.()
    marker.hidden=!point
    if(point){const [x,y]=project(point);marker.style.left=x+'px';marker.style.top=y+'px'}
    return r!.info.render.triangles>0
  }
  function visible(){
    if(owner!=='workbench'||!ticket.live()||r!==renderer||!r||r.getContext().isContextLost()||
      document.visibilityState!=='visible'||!document.hasFocus()||!canvas.isConnected||canvas.parentElement!==target||
      !canvas.width||!canvas.height||!w||!h||canvas.clientWidth!==w||canvas.clientHeight!==h||
      !r.info.render.triangles||!data.children.some(obj=>obj.visible))return false
    const box=canvas.getBoundingClientRect()
    return box.width>0&&box.height>0&&document.elementFromPoint(box.left+box.width/2,box.top+box.height/2)===canvas
  }
  function orient(view:AxisView|'iso'|'reset'){
    camera.position.fromArray(directions[view]).normalize().multiplyScalar(3*diag)
    camera.zoom=1;camera.updateProjectionMatrix();controls.update();render()
  }
  function measure(){
    const rect=target.getBoundingClientRect()
    const overlays=Array.from(target.parentElement!.querySelectorAll('.gizmo, .scale, .clip-controls'))
    const settings=target.closest('article')?.querySelector('.palette [role=dialog]')
    if(settings)overlays.push(settings)
    const scaleIndex=overlays.findIndex(el=>el.classList.contains('scale'))
    reserved=overlays.map(el=>{
      const b=el.getBoundingClientRect()
      return [b.left-rect.left-5,b.top-rect.top-5,b.right-rect.left+5,b.bottom-rect.top+5]
    })
    if(scaleIndex<0)return w/2
    // Reserve the pressure scale on the first frame so field changes do not move the camera.
    const [left,,right]=reserved[scaleIndex]
    const fullWidth=parseFloat(getComputedStyle(overlays[scaleIndex]).getPropertyValue('--physical-scale'))
    return Math.min(left,right-fullWidth-10)-w/2-10
  }
  function syncSize(){
    w=target.clientWidth;h=target.clientHeight
    if(!w||!h)return false
    // Leave room for the legend without shrinking the model to a sliver on narrow screens.
    const offset=f?Math.max(0,(720-w)/4):0,clearance=measure()+offset
    const radius=diag*Math.max(.64,.64*h/w,h/(4*clearance))
    camera.left=radius*(2*offset-w)/h;camera.right=radius*(2*offset+w)/h
    camera.top=radius;camera.bottom=-radius
    const dpr=Math.min(devicePixelRatio,2)
    if(r!.getPixelRatio()!==dpr)r!.setPixelRatio(dpr)
    camera.updateProjectionMatrix()
    if(canvas.width!==Math.floor(w*dpr)||canvas.height!==Math.floor(h*dpr)||canvas.style.width!==w+'px')r!.setSize(w,h)
    return true
  }
  function resize(){
    if(syncSize())schedule()
  }
  const unobserve=observeSize(target,resize)
  // Recheck overlays when a modal drawer or a breakpoint changes the layout.
  const layout=new MutationObserver(()=>{measure();schedule()})
  layout.observe(target.closest('main,.st-locked')!,{childList:true})
  let index:ReturnType<typeof picker>|undefined
  function setPicker(obj:T.Mesh|undefined,status:(message:string)=>void){
    index?.dispose();index=undefined
    if(obj&&owner!=='report'){
      try{index=picker(obj,onHit,status)}catch{status('拾取暂不可用，请切换到外表面。')}
    }else status('')
  }
  function intersect(e:MouseEvent){
    const rect=canvas.getBoundingClientRect(),ray=new T.Raycaster()
    const [u,v]=relative(e,rect)
    ray.setFromCamera(new T.Vector2(2*u-1,2*v-1),camera)
    if(index){index.pick(ray.ray,clip);return}
    if(!f)return
    const shell=data.children.filter(child=>child.visible&&!(child as T.Mesh).geometry.index)
    onHit(visibleHit(ray.intersectObjects<T.Mesh<T.BufferGeometry,T.ShaderMaterial>>(shell,false)))
  }
  let down:number[]|undefined
  function start(e:PointerEvent){down=[e.clientX,e.clientY]}
  function click(e:MouseEvent){
    const start=down;down=undefined
    if(start&&Math.hypot(start[0]-e.clientX,start[1]-e.clientY)>4)return
    intersect(e)
  }
  controls.addEventListener('change',schedule)
  canvas.addEventListener('pointerdown',start,true);canvas.addEventListener('click',click)
  canvas.addEventListener('webglcontextlost',onLost)
  if(remember?.position){
    camera.position.fromArray(remember.position).normalize().multiplyScalar(3*diag);camera.zoom=remember.zoom??1;controls.update()
  }else orient(initial??'reset')
  resize()
  if(testing)window.tm1Pixels=()=>{
    // Select a probe pixel on the data alone, never on a guide.
    helpers.lines.visible=shadow.visible=defects.visible=false
    try{r.render(scene,camera);return pixels(r)}finally{helpers.lines.visible=defects.visible=true;render()}
  }
  if(testing||benchmark||document.documentElement.dataset.workspaceMode==='test')window.tm1GPU=()=>({...r.info.memory})
  if(benchmark)window.tm1Rotate=()=>{
    const before=r.info.render.frame
    controls.autoRotate=true;controls.update(1/60);controls.autoRotate=false;render()
    if(r.info.render.frame!==before+1||!r.info.render.triangles)throw Error('相机旋转未触发有效绘制')
    return r.info.render.triangles
  }
  function capture(){
    if(target.clientWidth!==w||target.clientHeight!==h)syncSize()
    if(!r||!ticket.live()||r!==renderer||!w||!h||r.getContext().isContextLost())throw Error('三维画布不可用')
    const image=document.createElement('canvas')
    const scale=Math.min(2,2400/w,1800/h)
    image.width=Math.round(w*scale);image.height=Math.round(h*scale)
    const c=image.getContext('2d')!
    c.scale(scale,scale)
    render()
    c.drawImage(canvas,0,0,w,h)
    labels.draw(showPorts,camera,project,w,h,reserved,c)
    drawQuality?.(c)
    return image
  }
  return {data,clip,render,setPicker,markers,cancelPick(){index?.cancel()},orient,measure,capture,visible,epoch:ticket.epoch,guides(show:boolean,temperature:boolean){showPorts=show;helpers.update(show);labels.temperatures(temperature)},
    mark(p?:number[]){point=p?new T.Vector3().fromArray(p).add(root.position):undefined;schedule()},
    dispose(){
      if(remember)Object.assign(remember,{position:camera.position.toArray(),zoom:camera.zoom})
      index?.dispose();markers();annotations.remove()
      delete window.tm1Pixels
      if(pending!==undefined)cancelAnimationFrame(pending)
      delete window.tm1Rotate;layout.disconnect();unobserve();controls.removeEventListener('change',schedule);controls.dispose()
      canvas.removeEventListener('pointerdown',start,true);canvas.removeEventListener('click',click)
      shadow.geometry.dispose();shadow.material.dispose()
      canvas.removeEventListener('webglcontextlost',onLost)
      labels.guide?.remove();labels.svg.remove()
      axes.dispose();helpers.dispose();marker.remove();canvas.remove();scene.clear();data.clear();r.renderLists.dispose()
      if(ticket.live()&&r===renderer&&!r.getContext().isContextLost()){
        r.setPixelRatio(1)
        r.setSize(1,1,false)
      }
      ticket.release()
    }}
}
