import {invoke} from '@tauri-apps/api/core'
import {digest,holdNextDescriptor,transfers} from './mesh'
import {defaultMap,type ColorMap} from './colormaps'
import {groupTransfers,holdGroup} from './fieldGroups'
import {crosses,intersect,overlap} from './leaders'
import {bilinear,cell,idx,weights,type Field,type Report} from './data'
const q=(s:string)=>document.querySelector(s)
const text=(s:string)=>q(s)?.textContent||''
function assert(ok:unknown,what:string){if(!ok)throw new Error(what)}
function click(s:string){const b=[...document.querySelectorAll('button')].find(b=>b.textContent===s&&!b.disabled);if(!b)throw Error('button: '+s);b.click()}
async function wait(check:()=>unknown,label:string){
  const t=performance.now()
  while(!check()){
    if(q('[role=alert]'))throw Error(text('[role=alert]'))
    if(text('.scene-status').includes('WebGL'))throw Error(text('.scene-status'))
    if(performance.now()-t>90000)throw Error(label+': '+text('.status')+' '+text('.plan'))
    await new Promise(r=>setTimeout(r,50))
  }
}
function edit(input:HTMLInputElement,v:string){
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value')!.set!.call(input,v)
  input.dispatchEvent(new Event('input',{bubbles:true}))
}
function choose(group:string,item:string){
  const button=[...document.querySelectorAll<HTMLButtonElement>(`[aria-label="${group}"] button`)].find(b=>b.textContent===item)
  if(!button)throw Error(`${group}: ${item}`)
  button.click()
}
function checkSetupLabels(){
  const labels=[...document.querySelectorAll('.plan .port-leaders text')]
  assert(labels.length===4&&labels.every(el=>/^[AB] (入口|出口) · (空气|水|sCO₂|CO₂)$/.test(el.textContent!)),'setup port labels')
}
function checkPortArrows(){
  checkSetupLabels()
  const frame=q('.plan > svg')!,arrows=[...frame.querySelectorAll<SVGPathElement>('path[data-flow]')]
  const faces=[...frame.querySelectorAll(':scope > g:not([data-face]) > polygon')].map(p=>p.getBoundingClientRect())
  const openings=frame.querySelectorAll('[data-face] polygon')
  assert(arrows.length===4&&new Set(arrows.map(a=>a.dataset.flow)).size===4&&faces.length>0,'independent port arrows')
  for(const [i,arrow] of arrows.entries()){
    const b=arrow.getBoundingClientRect(),id=arrow.dataset.flow!,inlet=id.endsWith('inlet')
    const port=openings[i].getBoundingClientRect()
    const dx=port.left+port.right-b.left-b.right,dy=port.top+port.bottom-b.top-b.bottom
    const m=arrow.getScreenCTM()!
    assert(Math.abs(dx*m.b-dy*m.a)<.01&&(dx*m.a+dy*m.b)*(inlet?1:-1)>0,'arrow direction: '+id)
    assert(faces.every(r=>!overlap([b.left,b.top,b.right,b.bottom],[r.left,r.top,r.right,r.bottom])),'internal flow: '+id)
  }
}
function checkLeaders(hasLegend:boolean,view='等轴'){
  const svg=q('.surface .port-leaders')!,origin=svg.getBoundingClientRect()
  const bounds=(el:Element)=>{
    const b=el.getBoundingClientRect()
    return [b.left-origin.left,b.top-origin.top,b.right-origin.left,b.bottom-origin.top]
  }
  const obstacles=Array.from(document.querySelectorAll('.scene-frame .gizmo,.scene-frame .scale,.clip-controls'),bounds)
  assert(obstacles.length===1+Number(hasLegend)+Number(!!q('.scene[data-mode="2"]')),'missing scene overlay')
  assert(!q('.scene-frame .hint'),'unexpected floating hint')
  for(const [i,a] of obstacles.entries())assert(!obstacles.slice(i+1).some(b=>overlap(a,b)),'overlapping controls')
  if(!hasLegend){
    checkSetupLabels()
    const guide=q('.setup-guides')!
    assert(guide.querySelectorAll(':scope > path:not([hidden])').length===4&&guide.textContent?.includes('mm'),'setup annotations')
    obstacles.push(...Array.from(guide.querySelectorAll(':scope > path:not([hidden]),.dimensions:not([hidden])'),bounds))
  }
  const tags=[...svg.querySelectorAll('g[data-port]:not([hidden])')]
  assert(tags.length===4,'missing port: '+view)
  const labels=tags.map(tag=>bounds(tag.querySelector('text')!))
  const lines=tags.map(tag=>Array.from(tag.querySelector('polyline')!.points,p=>[p.x,p.y]))
  tags.forEach((tag,i)=>{
    const box=labels[i],others=obstacles.concat(labels.filter((_,j)=>j!==i))
    const points=lines[i]
    const dot=bounds(tag.querySelector('circle')!)
    assert(box[2]>box[0]&&box[0]>=0&&box[1]>=0&&box[2]<=origin.width&&box[3]<=origin.height,'clipped port')
    const linesExpected=q('.field-tools[data-quantity=temperature]')?2:1
    if(hasLegend)assert(tag.querySelectorAll('tspan').length===linesExpected&&tag.textContent?.match(/[←→↑↓⊙⊗]/g)?.length===1,'result port caption')
    assert(points.length===3&&Math.abs(Math.abs(points[2][0]-points[1][0])-14)<.001&&points[1][1]===points[2][1]&&others.every(b=>!overlap(box,b)&&!overlap(dot,b)&&
      !crosses(points[0],points[1],b)&&!crosses(points[1],points[2],b)),'port collision: '+view+tag.getAttribute('data-port'))
    for(const [a,k,e] of lines.slice(0,i)){
      for(const [p,q] of [[a,k],[k,e]])assert(!intersect(p,q,points[0],points[1])&&!intersect(p,q,points[1],points[2]),'crossing leaders')
    }
    const face=tag.getAttribute('data-port')!
    if(view[1]?.toLowerCase()===face[0]){
      const symbol=view==='+X'||view==='-Y'?'⊙':'⊗'
      assert(tag.textContent?.includes(symbol),'axial direction: '+view+face)
    }
  })
}
function checkScaleLayout(){
  for(const scale of document.querySelectorAll<HTMLElement>('.scale')){
    const box=scale.getBoundingClientRect()
    const base=scale.classList.contains('physical')?96:76
    assert(box.width>=base&&box.left>=0&&box.right<=innerWidth&&scale.scrollWidth<=scale.clientWidth&&
      scale.querySelector('div')!.getBoundingClientRect().width===13,'scale size')
    for(const label of scale.querySelectorAll('b,small,span')){
      const b=label.getBoundingClientRect()
      assert(b.left>=box.left&&b.right<=box.right&&b.top>=box.top&&b.bottom<=box.bottom,'scale label clipped')
    }
  }
}
function checkScalePhase(field:string,domain:string){
  checkScaleLayout()
  const scale=q('.scene-frame .scale')
  const phase=field.slice(-1).toUpperCase()
  assert(scale?.getAttribute('data-field-phase')===phase&&scale.getAttribute('data-domain-phase')===domain&&
    q('.scene')?.getAttribute('data-field')===field&&q('.scene')?.getAttribute('data-phase')===domain,
    'scale mismatch: '+field+' on '+domain)
  assert(!scale?.querySelector('em')&&!scale?.textContent?.includes('投影'),'unexpected projection text')
}
async function capture(mode:number,phase='S',field=''){
  await wait(()=>!q('.plan[data-stale=true]')&&window.tm1Pixels&&q(`.scene[data-ready=true][data-mode="${mode}"][data-phase="${phase}"][data-field="${field}"]`),'3D '+mode+phase+field)
  if(mode!==0&&field)await wait(()=>transfers.displayField===field&&transfers.displayHash.length===64,'display hash')
  click('等轴')
  const shot=window.tm1Pixels!()
  assert(shot.occupied>100,'blank 3D view')
  assert(shot.geometries===3&&shot.textures===(mode===0?2:Number(!!field)),`GPU resources not retired: ${shot.geometries}/${shot.textures}`)
  const t=shot.transfers
  assert(!t.pending&&!t.errors&&t.opened===t.discarded+t.consumed,'unreleased mesh')
  if(mode!==0){
    if(field)checkScalePhase(field,phase)
    assert(t.descriptor?.phase===phase&&t.geometryHash.length===64,'missing mesh provenance')
    assert(q('.scene')?.getAttribute('data-topology')===t.descriptor?.topology&&
      Number(q('.scene')?.getAttribute('data-triangles'))===t.descriptor?.triangle_count,'wrong scene metadata')
  }
  checkLeaders(!!field)
  return shot
}
function clickRay(shot:{x:number;y:number}){
  const canvas=q('.surface canvas')!,box=canvas.getBoundingClientRect()
  const clientX=box.left+shot.x*box.width,clientY=box.top+shot.y*box.height
  assert(document.elementFromPoint(clientX,clientY)===canvas,'obscured 3D pick')
  canvas.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX,clientY}))
}
async function probe3D(shot:{x:number;y:number},lattice=false){
  clickRay(shot)
  await wait(()=>q('[data-probe]'),'3D pick')
  const p=JSON.parse(q('[data-probe]')!.getAttribute('data-probe')!)
  const f=(window as unknown as {tm1Field:Field}).tm1Field
  const [i,j,k]=f.axes.map((axis,d)=>{
    const x=p.world[d],n=axis.length-1
    assert(x>=0&&x<=axis[n],'outside grid')
    const end=axis.findIndex(edge=>edge>x)
    const index=end===-1?n-1:end-1
    assert(index===p.index[d],'wrong picked cell')
    return index
  })
  const rows=document.querySelectorAll<HTMLElement>('[data-probe] .cell-value [data-exact]')
  assert(rows.length===3,'missing original values')
  const values=Array.from(rows,(row,n)=>{
    const t=f.values[n][(i*f.shape[1]+j)*f.shape[2]+k]
    assert(row.dataset.exact===String(t)&&row.title===`${t} K`&&row.textContent===`${t.toFixed(4)} K`,'wrong original value')
    return Number(row.dataset.exact)
  })
  assert(lattice?Number.isFinite(p.vertex?.value)&&text('[data-probe]').includes('顶点插值'):!p.vertex,'vertex temperature')
  const value=p.vertex?.value??values[['Ta','Tb','Ts'].indexOf(q('.scene')!.getAttribute('data-field')!)]
  assert(q('.pointer')?.getAttribute('data-kelvin')===String(value)&&q('.reading')?.getAttribute('data-exact')===String(value),'probe pointer')
  return {...p,values}
}
function checkToolbar(){
  const bar=q('.field-tools')!,{top,bottom}=bar.getBoundingClientRect()
  assert(bar.scrollWidth<=bar.clientWidth,`toolbar overflow: ${bar.scrollWidth}/${bar.clientWidth} ${bar.textContent}`)
  for(const item of bar.querySelectorAll(':scope > *,button')){
    const b=item.getBoundingClientRect()
    if(!b.width)continue
    assert(Math.abs(b.top+b.bottom-top-bottom)<3&&item.scrollWidth<=item.clientWidth+1,'wrapped or clipped: '+item.textContent)
  }
}
async function openPalette(){
  const trigger=q('.palette > button') as HTMLButtonElement
  trigger.click()
  await wait(()=>q('.palette [role=listbox]')&&q('.palette [role=switch]'),'open palette')
  assert(document.activeElement===q('.palette [aria-selected=true]'),'palette focus')
  const dialog=q('#colormaps')!
  assert(dialog.scrollWidth<=dialog.clientWidth,'settings overflow')
  let bottom=0
  for(const row of dialog.querySelectorAll('[role=switch],.setting')){
    const b=row.getBoundingClientRect()
    assert(b.top>=bottom&&row.scrollWidth<=row.clientWidth,'settings row: '+row.textContent)
    bottom=b.bottom
  }
  const arrows=q('.plot')&&q('.field-tools[data-quantity=speed]')
  assert(text('#colormaps').includes('速度方向箭头')===!!arrows,'arrow option visibility')
  return trigger
}
async function setShared(shared:boolean){
  const trigger=await openPalette(),button=q('.palette [role=switch]') as HTMLButtonElement
  assert(!button.closest('[role=listbox]')&&button.ariaChecked===String(!shared),'wrong initial range')
  button.focus();button.click()
  await wait(()=>button.ariaChecked===String(shared)&&text('.scale small')===(shared?'统一温标':'独立温标'),'switch range')
  assert(button.isConnected&&document.activeElement===button,'switch closed palette')
  button.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))
  await wait(()=>!q('.palette [role=dialog]')&&document.activeElement===trigger,'dismiss palette')
}
async function checkClip(solid:Awaited<ReturnType<typeof capture>>,frontY:number){
  choose('三维模式','剖切')
  await wait(()=>q('.clip-controls input'),'clip controls')
  const slider=q('.clip-controls input') as HTMLInputElement
  async function move(value:number){
    edit(slider,String(value))
    const axis='XYZ'.indexOf(text('.clip-controls [aria-pressed=true]'))
    const expected=+(current().tm1Field.grid.domain_m[axis]*value*1000).toFixed(3)+' mm'
    await wait(()=>text('.clip-controls output')===expected&&!q('[data-probe]'),'clip commit')
    assert(!q('[data-probe]'),'stale clipped probe')
  }
  async function axis(name:string){
    choose('剖切方向',name);await new Promise(requestAnimationFrame)
    assert(!q('[data-probe]'),'stale axis probe')
  }
  assert(text('.clip-controls [aria-pressed=true]')==='Y'&&slider.valueAsNumber===.5,'wrong default cut')
  const cuts=[]
  for(const name of ['Y','X','Z']){
    await axis(name)
    const half=await capture(2,'S','Ts')
    await move(.7)
    const moved=await capture(2,'S','Ts')
    await move(.5)
    const restored=await capture(2,'S','Ts')
    assert(half.hash!==solid.hash&&half.hash!==moved.hash&&half.hash===restored.hash,'unstable cut: '+name)
    cuts.push({name,half,moved,restored})
  }
  // Cut just beyond the visible entrance and repeat the same ray through the wall.
  await axis('Y')
  const span=current().tm1Field.grid.domain_m[1]
  await move((Math.floor(frontY/span*10000)+1)/10000)
  const threshold=Math.fround(slider.valueAsNumber*span),back=await probe3D(solid,true)
  assert(frontY<threshold&&back.world[1]>=threshold,'pick crossed the clipping plane')
  await axis('X');await move(.08)
  const tip=await capture(2,'S','Ts')
  const tipProbe=await probe3D(tip,true)
  clickRay(solid)
  await wait(()=>!q('[data-probe]'),'fully clipped ray still picked a wall')
  choose('三维模式','晶格')
  const full=await capture(1,'S','Ts')
  assert(full.hash===solid.hash,'clip did not restore the lattice')
  for(const k of ['described','opened','consumed','geometryRebuilds','recolorCount','geometryHash','displayHash','descriptor'] as const)
    assert(full.transfers[k]===solid.transfers[k],'clip changed mesh: '+k)
  return {cuts,threshold,back,tipProbe,full}
}
const point=()=>JSON.parse(q('[data-probe]')!.getAttribute('data-probe')!)
async function physical3D(restore:string){
  const original=point(),before={...transfers},f=current().tm1Field,rows=[]
  const cut=text('.clip-controls output')
  for(const [button,code] of [['压力','P_report_A'],['流体 B','P_report_B'],['速度','vmag_A'],['流体 B','vmag_B'],['压力','P_report_B'],['流体 A','P_report_A'],['速度','vmag_B'],['流体 A','vmag_A'],['温度',restore]]){
    click(button)
    await wait(()=>transfers.displayField===code&&transfers.displayHash.length===64,code)
    const p=point(),value=Number(q('.reading')!.getAttribute('data-exact'))
    assert(current().tm1Field===f&&JSON.stringify([p.world,p.index,p.vertex?.indices,p.vertex?.weights])===
      JSON.stringify([original.world,original.index,original.vertex?.indices,original.vertex?.weights]),'probe moved')
    assert(text('.clip-controls output')===cut&&q('.pointer')?.getAttribute('data-exact')===String(value),'cut or scale pointer')
    for(const k of ['described','opened','consumed','geometryRebuilds','shellBuilds','geometryHash'] as const)
      assert(transfers[k]===before[k],'geometry changed: '+k)
    if(original.vertex)checkScalePhase(code,'S')
    else checkScaleLayout()
    if(code===restore)break
    assert(!q('.port-leaders tspan + tspan')&&!text('[aria-label="采样相"]').includes('固体'),'non-temperature labels')
    assert(q('.reading')!.getAttribute('title')===`${value} ${code.startsWith('P')?'Pa':'m/s'}`,'active unit')
    if(rows.length<4)rows.push({code,p,value,hash:transfers.displayHash,origin:transfers.displayOrigin})
  }
  return rows
}
async function physicalSlice(dim:number){
  const f=current().tm1Field
  const size=()=>JSON.stringify(Array.from(document.querySelectorAll('.plot canvas'),e=>{
    const {left,width,height}=e.getBoundingClientRect()
    return [left,width,height]
  }).slice(0,2))
  const initial=size()
  click('压力');await wait(()=>text('.scale small')==='绝对压力 · 独立量程','pressure pair')
  checkToolbar()
  assert(document.querySelectorAll('.plot').length===2&&text('.scale b')==='P / kPa','pressure plots')
  checkScaleLayout()
  for(const scale of document.querySelectorAll('.scale')){
    const ticks=Array.from(scale.querySelectorAll('span'),s=>s.textContent)
    assert(ticks.length===3&&new Set(ticks).size===3,'pressure ticks')
  }
  const trigger=await openPalette()
  click('A/B 统一量程');await wait(()=>text('.plots > .scale small')==='绝对压力 · 统一量程','shared pressure')
  click('A/B 统一量程');trigger.click();await wait(()=>!q('.palette [role=dialog]'),'close pressure')
  assert(size()===initial,'pressure resized the plots')
  const before=groupTransfers.described
  click('速度');await wait(()=>q('.field-tools[data-quantity=speed]'),'velocity pair')
  await openPalette()
  assert(size()===initial&&!q('.vectors')&&groupTransfers.described===before+Number(dim===2),'default speed layer')
  click('速度方向箭头');await wait(()=>document.querySelectorAll('.vectors path').length===2,'velocity arrows')
  const loaded=groupTransfers.described
  assert(loaded===before+Number(dim===2)+2,'velocity side transfers')
  checkScaleLayout()
  assert(text('.scale b')==='|u| / m/s'&&(dim===2||text('.hint').includes('面内矢量')),'velocity units')
  click('速度方向箭头');await wait(()=>!q('.vectors'),'hide arrows')
  click('速度方向箭头');await wait(()=>document.querySelectorAll('.vectors').length===2,'show cached arrows')
  assert(groupTransfers.described===loaded,'velocity cache miss')
  click('速度方向箭头');trigger.click();await wait(()=>!q('.vectors')&&!q('#colormaps'),'close speed settings')
  const canvas=document.querySelectorAll('canvas')[1],b=canvas.getBoundingClientRect()
  canvas.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX:b.x+b.width*.42,clientY:b.y+b.height*.38}))
  await wait(()=>text('.readings h3').includes('清除'),'velocity probe')
  ;(q('.readings summary') as HTMLElement).click()
  await wait(()=>document.querySelectorAll('.all-values [data-exact]').length===7+dim&&text('.all-values h3').includes('流体 B'),'components')
  const values=Array.from(document.querySelectorAll<HTMLElement>('.all-values [data-exact]'),e=>Number(e.dataset.exact))
  assert(f===current().tm1Field,'field replaced')
  return {values,index:point().index.slice(0,dim)}
}
async function followDomains(){
  const palette=await openPalette()
  assert(text('[aria-label="晶格相"] [aria-pressed=true]')==='跟随','default geometry phase')
  palette.click()
  const before={...transfers}
  choose('采样相','流体 A')
  const a=await capture(1,'A','Ta')
  await probe3D(a,true)
  choose('采样相','流体 B')
  const b=await capture(1,'B','Tb')
  assert(!q('[data-probe]'),'stale triangle')
  await probe3D(b,true)
  assert(transfers.consumed===before.consumed+2,'missing channel meshes')
  const warm={...transfers},rows=[]
  for(const mode of [1,2]){
    if(mode===2)choose('三维模式','剖切')
    for(const [phase,field,label] of [['B','Tb','流体 B'],['A','Ta','流体 A']]){
      choose('采样相',label)
      const t=await capture(mode,phase,field)
      if(phase==='A')assert(!q('[data-probe]'),'stale triangle on a cached channel')
      for(const [name,code] of [['压力','P_report_'],['速度','vmag_']]){
        click(name)
        const shot=await capture(mode,phase,code+phase)
        assert(shot.transfers.geometryHash===t.transfers.geometryHash&&
          shot.transfers.geometryRebuilds===t.transfers.geometryRebuilds,'wrong channel')
        rows.push({phase,mode,code:code+phase,hash:shot.transfers.displayHash,origin:shot.transfers.displayOrigin})
      }
      click('温度')
      const restored=await capture(mode,phase,field)
      assert(restored.transfers.geometryRebuilds===t.transfers.geometryRebuilds,'channel rebuilt on restore')
    }
    choose('采样相','固体')
    const s=await capture(mode,'S','Ts')
    assert(s.transfers.geometryHash===before.geometryHash,'solid cache')
  }
  choose('三维模式','晶格');await capture(1,'S','Ts')
  for(const k of ['described','opened','consumed'] as const)assert(transfers[k]===warm[k],'cached mesh RPC: '+k)
  return {a,b,rows}
}
async function checkScene(){
  const shell=await capture(0,'S','Ts'),shellProbe=await probe3D(shell)
  const exterior=await physical3D('Ts')
  const clear=q('.readings h3 button') as HTMLButtonElement
  assert(clear.textContent==='清除','inspector probe control')
  clear.click()
  await wait(()=>!q('.readings button,.pointer,[data-probe],.surface .probe:not([hidden])'),'clear probe')
  choose('三维模式','晶格')
  const solid=await capture(1,'S','Ts'),meshProbe=await probe3D(solid,true)
  const clip=await checkClip(solid,meshProbe.world[1])
  const palette=q('.palette > button[aria-haspopup=dialog]') as HTMLButtonElement
  assert(palette.dataset.colormap==='Turbo','wrong default palette')
  const width=palette.offsetWidth
  checkToolbar()
  async function changeScale(value:ColorMap|'all'|'field'){
    if(value==='all'||value==='field'){
      await setShared(value==='all')
    }else{
      await openPalette()
      const option=`[role=option][data-colormap="${value}"]`
      await wait(()=>q(option),'open palette')
      const button=q(option) as HTMLButtonElement,b=button.getBoundingClientRect()
      assert(button.contains(document.elementFromPoint(b.left+b.width/2,b.top+b.height/2)),'obscured palette option')
      button.click()
      await wait(()=>palette.dataset.colormap===value&&!q(option),'select palette')
    }
    await new Promise(requestAnimationFrame)
    checkToolbar()
    assert(palette.offsetWidth===width&&q('.scale')!.getBoundingClientRect().width===76&&!q('.scale > div > div'),'scale layout')
    const shot=await capture(1,'S','Ts')
    for(const k of ['described','opened','consumed','geometryRebuilds','recolorCount'] as const)
      assert(shot.transfers[k]===solid.transfers[k],'scale changed mesh: '+k)
    return shot.hash
  }
  const cool=await changeScale('Coolwarm'),viridis=await changeScale('Viridis'),plasma=await changeScale('Plasma')
  const inferno=await changeScale('Inferno')
  assert(new Set([solid.hash,cool,viridis,plasma,inferno]).size===5,'palette unchanged')
  await changeScale('field')
  await changeScale(defaultMap)
  assert(await changeScale('all')===solid.hash,'unstable scale restore')
  assert(solid.hash!==shell.hash,'identical mesh and shell')
  const domains=await followDomains()
  assert(new Set([solid,domains.a,domains.b].map(s=>s.transfers.geometryHash)).size===3,'duplicate geometry')
  await openPalette();choose('晶格相','固体 S');palette.click()
  const locked=await capture(1,'S','Ts')
  click('流体 A')
  const recolored=await capture(1,'S','Ta'),recoloredProbe=await probe3D(recolored,true)
  assert(solid.hash!==recolored.hash&&locked.transfers.displayHash!==recolored.transfers.displayHash,'field projection')
  click('固体')
  const restored=await capture(1,'S','Ts')
  click('流体 A')
  const repeated=await capture(1,'S','Ta')
  const wire=locked.transfers
  for(const [i,shot] of [recolored,restored,repeated].entries()){
    const t=shot.transfers
    assert(t.described===wire.described&&t.opened===wire.opened&&t.consumed===wire.consumed&&t.geometryRebuilds===wire.geometryRebuilds,'field change requested or rebuilt geometry')
    assert(t.lastHash===wire.lastHash&&t.geometryHash===wire.geometryHash&&t.descriptor===wire.descriptor,'wire changed')
    assert(t.recolorCount===wire.recolorCount+i+1,'missing in-place update')
  }
  assert(restored.transfers.displayHash===wire.displayHash&&repeated.transfers.displayHash===recolored.transfers.displayHash,'unstable recolor')
  await openPalette();choose('晶格相','流体 B');palette.click()
  const b=await capture(1,'B','Ta')
  assert(b.hash!==recolored.hash&&b.transfers.geometryHash===domains.b.transfers.geometryHash&&
    b.transfers.geometryHash!==wire.geometryHash&&b.transfers.displayHash!==domains.b.transfers.displayHash,'channel projection')
  await openPalette();choose('晶格相','固体 S');palette.click()
  const again=await capture(1,'S','Ta')
  assert(again.transfers.geometryHash===wire.geometryHash&&again.transfers.displayHash===recolored.transfers.displayHash,'local and wire scalars differ')
  await openPalette()
  const toggle=q('.palette [aria-label="端口标注"]') as HTMLButtonElement
  toggle.click();await wait(()=>document.querySelectorAll('[data-port][hidden]').length===4,'hide ports')
  toggle.click();palette.click()
  await wait(()=>!q('.palette [role=dialog]')&&!q('[data-port][hidden]'),'restore ports')
  const ball=(id:string)=>q(`.gizmo [data-view="${id}"]`) as HTMLButtonElement
  const dial=q('.gizmo-dial')!.getBoundingClientRect(),lines=[...document.querySelectorAll<SVGLineElement>('.gizmo-dial line')]
  assert(dial.width===88&&dial.height===88&&lines.length===3&&lines.every(l=>!l.x1.baseVal.value&&!l.y1.baseVal.value),'positive half axes')
  function checkAxis(id:string,front:string,back:string){
    const button=ball(id),b=button.getBoundingClientRect()
    assert(b.width===(id[0]==='+'?16:10)&&b.height===b.width,'axis diameter: '+id)
    assert(document.elementFromPoint(b.x+b.width/2,b.y+b.height/2)===button,'obscured axis: '+id)
    button.click()
    assert(!ball(front).hidden&&ball(back).hidden&&window.tm1Pixels!().occupied>50,'wrong view: '+front)
    checkLeaders(true,front)
  }
  for(const axis of ['X','Y','Z'])for(const sign of ['+','-']){
    const view=sign+axis,reverse=(sign==='+'?'-':'+')+axis
    click('等轴')
    checkAxis(view,view,reverse)
    checkAxis(view,reverse,view)
  }
  click('复位');assert(window.tm1Pixels!().occupied>50,'blank reset');checkLeaders(true,'复位')
  click('等轴');await new Promise(requestAnimationFrame)
  await probe3D(again,true)
  const lattice=await physical3D('Ta')
  choose('三维模式','剖切');const slice=await capture(2,'S','Ta')
  await probe3D(slice,true)
  const clipped=await physical3D('Ta')
  return {shell,shellProbe,clip,solid,meshProbe,domains,locked,recolored,recoloredProbe,restored,repeated,b,again,exterior,lattice,clipped}
}
type Wire = Report & {sha256:string;calibration_evidence:import('./calibration').Evidence}
const current = () => window as unknown as {tm1Check:Wire;tm1Field:Field}
const plots = () => Promise.all([...document.querySelectorAll<HTMLCanvasElement>('.plot canvas')].map(canvas => {
  const pixels = canvas.getContext('2d')!.getImageData(0,0,canvas.width,canvas.height)
  return digest(pixels.data.buffer)
}))
async function checkDraft(){
  const [nx,ny,nz]=document.querySelectorAll<HTMLInputElement>('.counts input')
  const input=(label:string)=>q(`[aria-label="${label}"]`) as HTMLInputElement
  const wall=input('壁厚'),cell=input('胞元尺寸'),ta=input('A 侧入口温度'),raw=ta.value
  const counts=()=>[nx,ny,nz].map(e=>e.value).join()
  async function ready(topology:string,x:number,y:number){
    await new Promise(requestAnimationFrame)
    await wait(()=>q('.plan > svg')&&q('header .primary:not(:disabled)')&&text('footer').includes(`${x} × ${y}`),'grid: '+topology)
    assert(counts()===`${x},${y},1`&&nz.disabled&&text('.row .seg [aria-pressed=true]')===topology,'draft counts')
  }
  async function invalid(field:HTMLInputElement,value:string){
    const before=counts()
    edit(field,value)
    await wait(()=>q('[role=alert]'),'invalid geometry')
    assert(q('header .primary:disabled')&&q('.plan[data-stale=true] > svg')&&
      text('.preview-stale').includes('请修正输入')&&counts()===before,'invalid geometry replaced the last valid grid')
  }
  await ready('Gyroid',132,31)
  click('Diamond');await ready('Diamond',175,40)
  await invalid(wall,'3.5');edit(wall,'0.6');await ready('Diamond',175,40)
  edit(nx,'86');await ready('Diamond',86,40)
  click('Gyroid');await ready('Gyroid',86,40)
  await invalid(cell,'');edit(cell,'6');await ready('Gyroid',86,40)
  click('恢复模板');await ready('Gyroid',132,31)
  click('Diamond');await ready('Diamond',175,40)
  edit(cell,'6');edit(ta,'420.125');await ready('Diamond',218,50)
  assert(ta.value==='420.125','pending preview replaced inlet')
  edit(wall,'0.4');await ready('Diamond',190,44)
  click('恢复模板');await ready('Gyroid',132,31)
  assert(ta.value===raw&&cell.value==='7'&&wall.value==='0.6','preset values')
}
async function historyCheck(){
  const list = text('.history')
  assert(document.querySelectorAll('[data-run]').length===5,'missing completed jobs')
  edit(q('.counts input') as HTMLInputElement,'11')
  await wait(()=>text('footer').includes('11 × 23 × 23'),'draft grid')
  edit(q('[aria-label="A 侧入口温度"]') as HTMLInputElement,'392.75')
  await wait(()=>text('footer').includes('392.75'),'draft temperature')
  const draft = () => [...document.querySelectorAll<HTMLInputElement>('aside input')].map(el=>el.value)
  const before = draft()
  async function select(n:number){
    const button = q(`[data-run="${n}"]`) as HTMLButtonElement
    button.click()
    await wait(()=>button.getAttribute('aria-pressed')==='true',`history #${n}`)
    const {tm1Check:wire,tm1Field:field} = current()
    assert(wire.descriptor.job_id===button.dataset.job,'wrong history job')
    assert(button.textContent?.includes(wire.converged?'已收敛':'未收敛'),'wrong history convergence')
    assert(button.textContent?.includes('适用范围未通过')===(wire.requirements.applicability===false&&!wire.nuOnlyApplicability),'wrong history applicability')
    assert(text('.status').includes('适用范围未通过')===(wire.requirements.applicability===false&&!wire.nuOnlyApplicability),'wrong header applicability')
    return {wire,grid:field.grid,summary:text('footer'),status:text('.status')}
  }
  const first = await select(1)
  await wait(()=>q('.plot canvas[height]'),'restored 2D')
  const pixels = await plots()
  let resume!:()=>void
  holdGroup(new Promise<void>(resolve=>{resume=resolve}))
  const {described,discarded}=groupTransfers
  click('压力');await wait(()=>groupTransfers.described===described+1,'held pressure')
  const second = await select(2)
  resume();await wait(()=>groupTransfers.discarded===discarded+1,'discard old group')
  const shell = await capture(0,'S','Ts')
  choose('三维模式','晶格')
  const solid = await capture(1,'S','Ts')
  click('流体 A')
  const channel = await capture(1,'A','Ta')
  click('算例')
  await wait(()=>q('.plan > svg'),'return to draft')
  assert(JSON.stringify(before)===JSON.stringify(draft()) && q('.row .seg [aria-pressed=true]')?.textContent==='Diamond','draft lost')
  assert(list===text('.history'),'history changed')
  return {first,second,pixels,shell,solid,channel,before,after:draft()}
}
export async function verify(){
  const cases:unknown[]=[],report:Record<string,unknown>={passed:false,cases}
  try{
    await wait(()=>q('.plan > svg'),'connect');report.readyMs=performance.now()
    await checkDraft()
    click('TPMS 晶格');await wait(()=>text('.plan').includes('二维算例没有三维晶格'),'2D guard')
    click('端口布局');await wait(()=>q('.plan > svg'),'layout')
    const ids=['air-2d','air-3d','shanghai-2d','shanghai-3d']
    const shapes=[[121,28],[17,17,17],[132,31],[53,24,24]]
    for(const [ordinal,i] of [0,1,2,3,1].entries()){
      ;(q('.project>button') as HTMLElement).click();await wait(()=>q('.menu button'),'presets')
      const template=q('[data-template-id="'+ids[i]+'"]') as HTMLButtonElement
      const name=template.querySelector('span')!.textContent!
      const isDiamond=ordinal===4,label=isDiamond?'Diamond 3D':name,shape=isDiamond?[23,23,23]:shapes[i],dim3=shape.length===3
      template.click()
      await wait(()=>text('.project').includes(name)&&text('footer').includes(shapes[i].join(' × '))&&q('.plan > svg'),label+' preview')
      click('端口布局')
      await wait(()=>q('.plan[data-stale=false] > svg[aria-label="物理端口布局"]'),label+' port layout')
      assert(document.querySelectorAll('[data-face]').length===4,'ports')
      assert(document.querySelectorAll('.plan pattern path').length===(dim3?6:2),'CAD sections')
      checkPortArrows()
      if(i>=2){
        const ta=q('[aria-label="A 侧入口温度"]') as HTMLInputElement
        const raw=ta.value,compact=ta.nextElementSibling!
        const slot=()=>JSON.stringify(compact.getBoundingClientRect()),before=slot()
        assert(getComputedStyle(compact).visibility==='visible'&&compact.getBoundingClientRect().width>0,'compact slot')
        ta.focus()
        assert(ta.value===raw&&getComputedStyle(compact).visibility==='hidden'&&slot()===before,'focus precision')
        ta.blur()
        assert(getComputedStyle(compact).visibility==='visible'&&slot()===before,'blur precision')
        assert(ta.value===raw&&ta.title===`完整值 ${raw} K`&&compact.textContent==='422.06','compact temperature')
        const range=JSON.parse(q('[data-face=y_max]')!.getAttribute('data-range')!).x
        assert(Math.abs(range[0]-.133)<1e-12&&Math.abs(range[1]-.175)<1e-12,'physical B inlet')
      }
      click('TPMS 晶格')
      if(!dim3)await wait(()=>text('.plan').includes('二维算例没有三维晶格')&&!q('.scene'),'2D setup')
      if(dim3){
        const gyroid=await capture(1)
        assert(document.querySelectorAll('[data-port]').length===4,'3D port labels')
        const toggle=q('.port-switch input') as HTMLInputElement
        toggle.click();await wait(()=>q('.setup-guides[hidden]'),'hide setup guides')
        assert(window.tm1Pixels!().hash!==gyroid.hash,'port tint')
        toggle.click();await wait(()=>q('.setup-guides:not([hidden])'),'restore setup guides')
        click('Diamond')
        await wait(()=>q('.scene[data-ready=true][data-topology=Diamond]')&&text('footer').includes(i===1?'23 × 23 × 23':'70 × 32 × 20'),'Diamond topology')
        const diamond=await capture(1)
        assert(gyroid.hash!==diamond.hash,'topology did not change pixels')
        choose('晶格相','流体 A');const a=await capture(1,'A')
        choose('晶格相','流体 B');const b=await capture(1,'B')
        assert(new Set([diamond.hash,a.hash,b.hash]).size===3,'phase preview pixels')
        if(ordinal===1){
          const before=transfers.discarded,latch=holdNextDescriptor()
          choose('晶格相','固体 S')
          let arrived=false;void latch.ready.then(()=>{arrived=true})
          try{
            await wait(()=>arrived,'pending descriptor')
            choose('晶格相','流体 A')
            await wait(()=>q('.scene[data-phase=A]'),'superseding selection')
          }finally{latch.unblock()}
          const fresh=await capture(1,'A')
          assert(transfers.discarded===before+1&&fresh.transfers.lastHash===a.transfers.lastHash,'stale mesh release')
          report.stale=fresh
        }
        if(!isDiamond){
          click('端口布局')
          await wait(()=>q('.plan > svg[aria-label="物理端口布局"]'),'leave lattice')
          click('Gyroid')
          await wait(()=>text('footer').includes(shape.join(' × '))&&q('.plan[data-stale=false] > svg'),'restore topology')
          click('TPMS 晶格')
        }else choose('晶格相','固体 S')
        const final=await capture(1)
        report[label+' setup']={gyroid,diamond,a,b,final}
      }
      click('求解网格');await wait(()=>q('.plan > svg path[data-grid-lines]')?.getAttribute('d'),'grid lines')
      checkPortArrows()
      assert(text('footer').includes(shape.join(' × ')),'final grid')
      if(isDiamond){
        edit(q('[aria-label="A 侧入口温度"]') as HTMLInputElement,'420.125')
        edit(q('[aria-label="B 侧入口温度"]') as HTMLInputElement,'320.375')
        await wait(()=>text('footer').includes('320.38')&&q('header .primary:not(:disabled)'),'changed inlets')
      }
      click('开始计算')
      if(dim3){
        await wait(()=>q('.surface canvas')||text('.surface').includes('WebGL'),label+' WebGL')
        assert((q('.surface canvas') as HTMLCanvasElement)?.getContext('webgl2'),'WebGL2 unavailable')
        assert(text('.field-head').includes(isDiamond?'Diamond':'Gyroid'),'result topology')
        const {inletsK,metrics}=current().tm1Field
        for(const [j,side] of ['A','B'].entries()){
          const outlet=metrics['T_out_'+side].value!
          const ports=[...document.querySelectorAll('.port-leaders text')]
          for(const [name,temp] of [['入口',inletsK[j]],['出口',outlet]] as const)
            assert(ports.some(el=>el.textContent!.includes(side+' '+name)&&el.lastChild?.textContent===`${temp.toFixed(1)} K`),'port temperature')
        }
        report[label+' scene']=await checkScene()
        click('二维')
      }
      await wait(()=>q('.plot canvas')?.getAttribute('height'),label+' field')
      if(dim3){
        const gpu=window.tm1GPU!()
        assert(!window.tm1Pixels&&gpu.geometries===0&&gpu.textures===0,'GPU cleanup: '+JSON.stringify(gpu))
        report[label+' cleanup']=gpu
      }
      const canvas=q('.plot canvas') as HTMLCanvasElement,box=canvas.getBoundingClientRect()
      assert(Math.abs(box.width/box.height-(i===1?2:182/42))<.01,'aspect ratio')
      checkToolbar()
      assert(document.querySelectorAll('.plot').length===3,'phase count')
      assert(text('aside').includes(shape.join(' × '))&&text('footer').includes(dim3?'W':'W/m'),'grid and units')
      const pixel=()=>canvas.getContext('2d')!.getImageData(0,0,canvas.width,canvas.height).data
      if(ordinal===0)report.initialPixels=await plots()
      const original=pixel();assert(original.some((v,j)=>j%4===3&&v!==0),'blank field')
      if(ordinal===2){
        // The ResizeObserver draws after React mounts the scale cards.
        const before=await plots(),water=document.querySelectorAll<HTMLCanvasElement>('.plot canvas')[1]
        const pixels=()=>water.getContext('2d')!.getImageData(0,0,water.width,water.height).data
        const initial=pixels(),changed=()=>pixels().some((v,i)=>v!==initial[i])
        await setShared(false);await wait(()=>document.querySelectorAll('.plot .scale').length===3&&changed(),'individual color scales')
        await setShared(true);await wait(()=>q('.plots > .scale')&&!changed(),'shared color scale')
        assert(JSON.stringify(before)===JSON.stringify(await plots()),'unstable 2D colors')
      }
      canvas.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX:box.x+box.width*.47,clientY:box.y+box.height*.52}))
      await wait(()=>text('aside').includes('固体 原值'),'cell probe');click('连续插值')
      await wait(()=>text('aside').includes('插值显示')&&pixel().some((v,j)=>v!==original[j]),'continuous mode')
      const {tm1Check:wire,tm1Field:{grid}}=current()
      assert(wire.descriptor.cell_shape.join()===shape.join(),'wire shape')
      const proof=wire.calibration_evidence
      assert(wire.nuOnlyApplicability===false&&proof?.version==='CalibrationEvidence/v1'&&proof.policy_id==='desktop_hx_v1'&&
        proof.stage==='solved'&&proof.overall.status==='extrapolated'&&proof.overall.reasons.some(r=>r.code==='measurement_unverified')&&
        !!q('aside .calibration[data-stage="solved"]'),'desktop solved calibration')
      assert(wire.status==='rejected'&&!q('.verdict.pass')&&!!q('.verdict .diagnostics'),'desktop design gates')
      assert(text('.status').includes('适用范围未通过')===(wire.requirements.applicability===false),'desktop applicability')
      const row=q(`[data-run="${ordinal+1}"]`) as HTMLButtonElement
      assert(row?.dataset.job===wire.descriptor.job_id&&row.querySelectorAll('.run-badges .ok').length===1&&
        row.textContent?.includes('实验标定外推'),'desktop history badges')
      if(i===3){
        const inlet=grid.ports.find(p=>p.side==='B'&&p.role==='inlet')!.discrete_coverage.axes.x
        assert(inlet.cell_count===13&&inlet.aligned_edges===false,'B inlet coverage')
        assert(!grid.warnings.length,'unexpected Shanghai grid warning')
      }
      cases.push({label,wire,grid,summary:text('footer'),status:text('.status'),probe:text('.readings'),width:box.width,height:box.height})
      report[label+' physical']=await physicalSlice(shape.length)
      click('算例');await wait(()=>q('.plan > svg'),'setup')
    }
    report.history=await historyCheck()
    const t=performance.now(),raw=await invoke<ArrayBuffer>('probe_transport'),dt=performance.now()-t
    const values=new Float64Array(raw)
    assert(values.length===3000000&&values.every((v,i)=>v===i),'f64 transport')
    report.transport={bytes:raw.byteLength,ms:dt,source:'synthetic ascending f64'}
    const axis=new Float64Array([0,.01,.1,.3]);assert(cell(axis,.01)===1&&cell(axis,.099)===1&&cell(axis,.3)===2,'edges')
    assert(idx({shape:[8,6,4]} as Field,[2,3,1])===61,'C order')
    const f={shape:[3,3],values:[new Float64Array([0,1,2,10,11,12,20,21,22])]} as Field
    assert(Math.abs(bilinear(f,0,0,weights(axis,.03),weights(axis,.1275))-6.5)<1e-12,'nonuniform interpolation')
    assert(bilinear(f,0,0,weights(axis,0),weights(axis,.3))===2,'clamped edges')
    report.transfers={...transfers}
    assert(!groupTransfers.errors&&groupTransfers.described===groupTransfers.consumed+groupTransfers.discarded,'group release')
    report.groupTransfers={...groupTransfers}
    report.passed=true
  }catch(e){report.error=String(e)}
  await invoke('record_check',{report})
}
