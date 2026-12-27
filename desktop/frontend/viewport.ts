import {picker} from './picker'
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
    if(obj&&f&&owner!=='report'){
      try{index=picker(obj,onHit,status)}catch{status('拾取暂不可用，请切换到外表面。')}
    }else status('')
  }
  function intersect(e:MouseEvent){
    const rect=canvas.getBoundingClientRect(),ray=new T.Raycaster()
    const [u,v]=relative(e,rect)
    ray.setFromCamera(new T.Vector2(2*u-1,2*v-1),camera)
    if(!f)return
    if(index){index.pick(ray.ray,clip);return}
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
    helpers.lines.visible=shadow.visible=false
    try{r.render(scene,camera);return pixels(r)}finally{helpers.lines.visible=true;render()}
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
    return image
  }
  return {data,clip,render,setPicker,cancelPick(){index?.cancel()},orient,measure,capture,visible,epoch:ticket.epoch,guides(show:boolean,temperature:boolean){showPorts=show;helpers.update(show);labels.temperatures(temperature)},
    mark(p?:number[]){point=p?new T.Vector3().fromArray(p).add(root.position):undefined;schedule()},
    dispose(){
      if(remember)Object.assign(remember,{position:camera.position.toArray(),zoom:camera.zoom})
      index?.dispose()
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
