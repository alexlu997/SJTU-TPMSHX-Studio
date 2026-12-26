import {invoke} from '@tauri-apps/api/core'
import {benchRun,call,connection,fieldTimings as marks} from './bridge'
import {phases,type Field,type FirstFrame} from './data'
import {transfers} from './mesh'
import {fieldCodes} from './recolor'
import {groupTransfers} from './fieldGroups'

const q=(s:string)=>document.querySelector<HTMLElement>(s)
const now=()=>performance.now()
const frame=()=>new Promise<number>(resolve=>requestAnimationFrame(resolve))
const sample=()=>call<{spans:{name:string;ms:number}[];sinceMainMs:number}>('bench_sample')
const scene=(mode:number,field?:string)=>q(`.scene[data-mode="${mode}"][data-ready=true]${field?`[data-field="${field}"]`:''}`)
let interrupted=false
function visible(){
  if(interrupted||document.visibilityState!=='visible'||!document.hasFocus())throw Error('性能测试窗口失去焦点或不可见')
}
async function wait(check:()=>unknown,label:string){
  const start=now()
  while(!check()){
    if(interrupted)visible()
    const error=q('[role=alert]')||q('.scene-status:not([role])')
    if(error&&!error.textContent?.includes('正在提取'))throw Error(error.textContent||label)
    if(now()-start>90000)throw Error(label+'超时')
    await frame()
  }
}
function click(text:string,scope=''){
  const b=[...document.querySelectorAll<HTMLButtonElement>(`${scope} button`)].find(b=>b.textContent===text&&!b.disabled)
  if(!b)throw Error('找不到按钮：'+text)
  b.click()
}
async function setting(group:string,value:string){
  const button=q('.palette > button')!
  button.click();await wait(()=>q('.palette [role=dialog]'),'显示设置')
  click(value,`[aria-label="${group}"]`)
  button.click();await wait(()=>!q('.palette [role=dialog]'),'关闭设置')
}
async function latency(action:()=>void,ready:()=>unknown){
  const start=now();action();await wait(ready,'交互');await frame();visible();return now()-start
}
function viewport(){
  const canvas=q('.surface canvas') as HTMLCanvasElement,gl=canvas.getContext('webgl2')!
  const ext=gl.getExtension('WEBGL_debug_renderer_info')
  return {renderer:ext?gl.getParameter(ext.UNMASKED_RENDERER_WEBGL):gl.getParameter(gl.RENDERER),dpr:devicePixelRatio,
    css:[canvas.clientWidth,canvas.clientHeight],buffer:[gl.drawingBufferWidth,gl.drawingBufferHeight],window:[innerWidth,innerHeight]}
}
async function rotate(){
  visible()
  click('等轴')
  const turn=window.tm1Rotate!
  let drawTriangles=0
  for(let i=0;i<15;i++){await frame();drawTriangles=turn()}
  const size=viewport(),intervals:number[]=[]
  let prev=await frame(),start=prev
  do{
    if(turn()!==drawTriangles)throw Error('旋转时三角面数发生变化')
    const next=await frame();intervals.push(next-prev);prev=next
  }while(prev-start<2500)
  visible()
  if(turn!==window.tm1Rotate||JSON.stringify(size)!==JSON.stringify(viewport()))throw Error('测试期间视口发生变化：'+JSON.stringify([size,viewport()]))
  const sorted=intervals.slice().sort((a,b)=>a-b),percentile=(p:number)=>sorted[Math.ceil(p*sorted.length)-1]
  return {viewport:size,drawTriangles,triangles:Number(q('[data-triangles]')?.dataset.triangles)||null,intervals,medianMs:percentile(.5),p95Ms:percentile(.95),rafFps:intervals.length*1000/(prev-start)}
}
async function lattice(field:string){
  const count=transfers.consumed
  const ms=await latency(()=>click('晶格'),()=>scene(1,field)&&transfers.consumed>count)
  return {ms,triangles:Number(q('[data-triangles]')?.dataset.triangles)}
}
function checkScalePhase(field:string,domain:string){
  const scale=q('.scene-frame .scale')
  if(scale?.dataset.fieldPhase!==field||scale.dataset.domainPhase!==domain||scale.querySelector('em'))
    throw Error('色标相与晶格相不匹配：'+field+' / '+domain)
}
async function recolor(detail:string){
  // Lock A to measure field changes on one geometry, including cross-phase projections.
  await setting('晶格相','流体 A')
  const before={...transfers},intervals:number[]=[],kernelMs:number[]=[]
  // Start and finish on Ta, with a separate cold switch to Ts.
  for(let i=0;i<21;i++){
    const index=2-i%3,code=fieldCodes[index]
    intervals.push(await latency(()=>click(phases[index],'.tools'),()=>scene(1,code)&&transfers.displayField===code))
    kernelMs.push(marks.projectMs)
    checkScalePhase('ABS'[index],'A')
  }
  // Include any delayed mesh request in the counters, not in the timings.
  await new Promise(resolve=>setTimeout(resolve,200))
  await setting('晶格相','跟随')
  const firstMs=intervals.shift()!,sorted=intervals.slice().sort((a,b)=>a-b)
  return {detail,firstMs,intervals,kernelMs,medianMs:(sorted[9]+sorted[10])/2,p95Ms:sorted[18],maxMs:sorted[19],
    described:transfers.described-before.described,opened:transfers.opened-before.opened,consumed:transfers.consumed-before.consumed,
    rebuilds:transfers.geometryRebuilds-before.geometryRebuilds,recolors:transfers.recolorCount-before.recolorCount}
}
async function physical(detail:string){
  const before={...transfers},cold:number[]=[],intervals:number[]=[]
  for(let i=0;i<24;i++){
    const [label,field]=[['压力','P_report_A'],['速度','vmag_A'],['温度','Ta']][i%3]
    const ms=await latency(()=>click(label,'.tools'),()=>scene(1,field)?.dataset.phase==='A'&&transfers.displayField===field)
    checkScalePhase('A','A')
    if(i<3&&detail==='低')cold.push(ms);else intervals.push(ms)
  }
  const sorted=intervals.slice().sort((a,b)=>a-b),pct=(p:number)=>sorted[Math.ceil(p*sorted.length)-1]
  const deltas=Object.fromEntries((['described','opened','consumed','geometryRebuilds','shellBuilds','recolorCount'] as const).map(k=>[k,transfers[k]-before[k]]))
  if(pct(.95)>=100||Object.entries(deltas).some(([k,v])=>v!==(k==='recolorCount'?24:0))||groupTransfers.consumed!==2||groupTransfers.errors)
    throw Error('物理场切换异常：'+JSON.stringify(deltas))
  return {detail,cold,intervals,p50:pct(.5),p95:pct(.95),deltas,groups:{...groupTransfers}}
}
async function domains(detail:string){
  const before={...transfers},rows=[]
  for(const i of [1,2,0,1,2,0]){
    const phase='ABS'[i],start=transfers.consumed
    const ms=await latency(()=>click(phases[i],'.tools'),()=>scene(1,fieldCodes[i])?.dataset.phase===phase)
    const rpc=transfers.consumed-start
    checkScalePhase(phase,phase)
    if(rpc!==Number(rows.length<2))throw Error('晶格相缓存异常：'+phase)
    rows.push({phase,ms,rpc,triangles:Number(q('.scene')?.dataset.triangles)})
  }
  for(const k of ['described','opened','consumed','geometryRebuilds'] as const)
    if(transfers[k]-before[k]!==(k==='geometryRebuilds'?6:2))throw Error('晶格切换异常：'+k)
  return {detail,rows}
}
async function soak(){
  const rows=[]
  for(let i=0;i<30;i++){
    const code=i%2?'Ts':'Ta',phase=i%2?'A':'B'
    click(i%2?'固体':'流体 A','.tools')
    await wait(()=>scene(0,code),'场切换')
    await lattice(code)
    await setting('晶格相',i%2?'流体 A':'流体 B')
    await wait(()=>scene(1,code)?.dataset.phase===phase&&!transfers.pending,'晶格相')
    click('剖切');await wait(()=>scene(2,code)&&q('.clip-controls'),'剖切')
    click(i%2?'压力':'速度');await wait(()=>scene(2,i%2?'P_report_A':'vmag_A'),'剖切着色')
    click('温度');await wait(()=>scene(2,code),'恢复温度')
    click('二维');await wait(()=>q('.plot canvas'),'卸载');await frame()
    const memory=window.tm1GPU!()
    rows.push({round:i+1,memory,...await sample()})
    if(memory.geometries||memory.textures||transfers.pending||transfers.errors||transfers.opened!==transfers.consumed+transfers.discarded)throw Error('切换后仍有资源未释放')
    click('三维');await wait(()=>scene(0,code),'三维');visible()
  }
  return rows
}
type Full={shape:number[];runs:number}
function clearRun(){delete benchRun.completed;delete benchRun.loaded}
async function realRun(shape:number[]){
  let first:FirstFrame|undefined
  const listen=(event:Event)=>{first??=(event as CustomEvent<FirstFrame>).detail}
  window.addEventListener('tm1-first-frame',listen)
  clearRun()
  try{
    visible()
    const t0=now()
    click('开始计算','header')
    await wait(()=>first,'可见首帧')
    visible()
    const {completed,loaded}=benchRun
    if(!completed||!loaded||!first)throw Error('缺少求解完成或首帧记录')
    const {generation,job,t_req,t4}=completed,{runtime}=job
    const {submitted_ms,raf_ms,view_epoch}=first
    if(generation!==connection()||first.generation!==generation||!first.visible||
       job.id!==first.job_id||job.id!==loaded.job_id||loaded.result_id!==first.result_id||
       runtime?.job_id!==job.id||runtime.stage!=='completed'||runtime.attempt_no!==loaded.attempt_no||
       runtime.result_id!==first.result_id||first.mode!==0||first.field!=='Ts'||
       scene(0,'Ts')?.querySelector('canvas')?.dataset.epoch!==String(view_epoch)||transfers.pending||transfers.errors||
       shape.join()!==loaded.shape.join()||loaded.topology!=='Gyroid'||!loaded.converged||
       !(t0<=t_req&&t_req<=t4&&t4<=submitted_ms&&submitted_ms<=raf_ms))throw Error('运行身份、网格、收敛或首帧时序不一致')
    const {postprocess_ms,ready_age_ms,solve_ms}=runtime
    if(postprocess_ms===undefined||ready_age_ms===undefined||solve_ms===undefined)throw Error('缺少求解后计时，无法判定首帧')
    const readyUpperMs=ready_age_ms+(raf_ms-t_req)
    const input=now(),triangles=window.tm1Rotate!()
    await frame();visible()
    if(!triangles)throw Error('首帧旋转失败')
    return {first,runtime,loaded,t0,t_req,t4,clickToCompletedMs:t4-t0,clickToFrameMs:raf_ms-t0,
      completedToSubmitMs:submitted_ms-t4,submitToFrameMs:raf_ms-submitted_ms,
      readyLowerMs:raf_ms-t4,readyUpperMs,postSolveUpperMs:postprocess_ms+readyUpperMs,statusRpcMs:t4-t_req,
      inputMs:now()-input,triangles,viewport:viewport(),marks:{...marks},rust:await sample()}
  }finally{window.removeEventListener('tm1-first-frame',listen)}
}

async function largeGrid({shape,runs}:Full,report:Record<string,unknown>){
  const inputs=document.querySelectorAll<HTMLInputElement>('.counts input')
  if(inputs.length!==3)throw Error('无法设置三维网格')
  for(const [i,input] of inputs.entries()){
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value')!.set!.call(input,String(shape[i]))
    input.dispatchEvent(new Event('input',{bubbles:true}))
  }
  const ready=()=>q('footer')?.textContent?.includes(shape.join(' × '))&&q('header .primary:not(:disabled)')&&q('.plan svg')
  const rows:Awaited<ReturnType<typeof realRun>>[]=[]
  report.runs=rows
  for(let i=0;i<runs;i++){
    if(i)q('nav button.setup')!.click()
    await wait(ready,'上海手动网格')
    const row=await realRun(shape)
    if(rows.some(r=>r.first.job_id===row.first.job_id||r.first.result_id===row.first.result_id))throw Error('重复使用了旧结果')
    rows.push(row)
  }
  click('流体 A','.tools');await wait(()=>scene(0,'Ta'),'流体 A')
  report.mesh=await lattice('Ta')
  const switches:unknown[]=[]
  report.recolor=switches
  for(const detail of ['低','中','高']){
    if(detail!=='低'){
      const count=transfers.consumed
      await setting('精细度',detail)
      await wait(()=>scene(1,'Ta')&&transfers.consumed>count,'精细度')
    }
    const triangles=Number(q('[data-triangles]')?.dataset.triangles),planMs=marks.planMs
    const row=await recolor(detail)
    switches.push({...row,triangles,planMs,rust:await sample()})
    if(!triangles||row.p95Ms>=100||row.described||row.opened||row.consumed||row.rebuilds||
       row.recolors!==21||transfers.pending||transfers.errors)throw Error(detail+'精细度重着色未通过')
  }
}

export async function run(replay:()=>Promise<Field>){
  const report:Record<string,unknown>={passed:false,userAgent:navigator.userAgent}
  try{
    await wait(()=>q('.plan svg')&&document.hasFocus(),'连接或窗口焦点')
    window.addEventListener('blur',()=>{interrupted=true})
    document.addEventListener('visibilitychange',()=>{interrupted=true})
    report.startup=await sample()
    const monitor=await invoke<{mode:string;full?:Full}>('bench_monitor');report.monitor=monitor
    if(monitor.full){
      q('.project>button')!.click();await wait(()=>q('.menu button'),'预设')
      q('[data-template-id="shanghai-3d"]')!.click()
      await wait(()=>q('footer')?.textContent?.includes('53 × 24 × 24')&&q('.plan svg'),'上海三维')
      await largeGrid(monitor.full,report)
    }else if(monitor.mode!=='startup'){
      if(monitor.mode==='job'){
        const f=await replay();report.job={id:f.job_id,result:f.result_id,shape:f.shape,converged:f.converged,inletsK:f.inletsK,metrics:f.metrics}
      }else{
        q('.project>button')!.click();await wait(()=>q('.menu button'),'预设')
        ;(q('[data-template-id="shanghai-3d"]') as HTMLButtonElement).click()
        await wait(()=>q('footer')?.textContent?.includes('53 × 24 × 24')&&q('.plan svg'),'上海三维')
        if(monitor.mode==='diamond'){
          click('Diamond');await frame();await wait(()=>q('footer')?.textContent?.includes('70 × 32 × 20')&&q('.plan svg')&&q('header .primary:not(:disabled)'),'Diamond')
        }
        click('开始计算')
      }
      await wait(()=>marks.submitted&&scene(0,'Ts'),'首帧');await frame();const nextFrame=now()
      const rust=await sample(),sum=(names:string[])=>rust.spans.filter(s=>names.includes(s.name)).reduce((a,b)=>a+b.ms,0)
      report.field={...marks,rust,describeMs:marks.described-marks.start,bytesMs:marks.received-marks.described,
        bytesIpcResidualMs:marks.received-marks.described-sum(['read','validate','releaseRpc']),unpackMs:marks.unpacked-marks.received,
        renderSubmitMs:marks.submitted-marks.unpacked,throughSubmitMs:marks.submitted-marks.start,throughRafMs:nextFrame-marks.start}
      report.label=q('.field-head')?.textContent
      report.shell=await rotate()
      q('.gizmo [data-view="+Z"]')!.click();await frame()
      const canvas=q('.surface canvas')!,rect=canvas.getBoundingClientRect()
      report.probeMs=await latency(()=>canvas.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX:rect.left+.47*rect.width,clientY:rect.top+.53*rect.height})),()=>q('.readings button'))
      report.cachedFieldMs=await latency(()=>click('流体 A','.tools'),()=>scene(0,'Ta'))
      report.mesh=await lattice('Ta')
      report.meshSpans=await sample()
      const baseline={...transfers}
      click('剖切');await wait(()=>scene(2,'Ta')&&q('.clip-controls'),'剖切')
      const cut=q('.clip-controls')!.getBoundingClientRect(),frameBox=q('.scene-frame')!.getBoundingClientRect()
      if(Math.abs(cut.left+cut.right-frameBox.left-frameBox.right)>1||
        Math.abs(frameBox.bottom-cut.bottom-(frameBox.width<920?46:10))>1)throw Error('剖切控制条未底部居中')
      const slider=q('.clip-controls input') as HTMLInputElement,label=q('.clip-controls output')!,before=label.textContent
      report.clipMs=await latency(()=>{
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value')!.set!.call(slider,'.75')
        slider.dispatchEvent(new Event('input',{bubbles:true}))
      },()=>label.textContent!==before)
      click('晶格');await wait(()=>scene(1,'Ta'),'恢复晶格')
      for(const k of ['described','opened','consumed','geometryRebuilds','recolorCount'] as const)
        if(transfers[k]!==baseline[k])throw Error('剖切改变晶格：'+k)
      const switches:unknown[]=[];report.recolor=switches
      const fields:unknown[]=[];report.physical=fields
      const domainSwitches:unknown[]=[];report.domains=domainSwitches
      const rotations:unknown[]=[];report.latticeRotation=rotations
      for(const detail of ['低','中','高']){
        if(detail!=='低'){
          const count=transfers.consumed
          await setting('精细度',detail);await wait(()=>scene(1,'Ta')&&transfers.consumed>count,'精细度')
        }
        if(monitor.mode==='scene'||monitor.mode==='diamond'){
          fields.push(await physical(detail))
          domainSwitches.push(await domains(detail))
          const row=await recolor(detail);switches.push(row)
          if(row.p95Ms>=300||row.described||row.opened||row.consumed||row.rebuilds||row.recolors!==21||transfers.pending||transfers.errors)
            throw Error(detail+'精细度重着色未通过')
        }
        rotations.push({detail,...await rotate(),...await sample()})
      }
      if(monitor.mode==='scene'){
        const count=transfers.consumed
        await setting('精细度','低');await wait(()=>scene(1,'Ta')&&transfers.consumed>count,'低精度')
        click('外表面');await wait(()=>scene(0,'Ta'),'外表面')
        click('固体','.tools');await wait(()=>scene(0,'Ts'),'固体');report.baseline=await sample()
        report.soak=await soak();report.transfers={...transfers}
      }
    }
    visible();report.passed=true
  }catch(error){
    report.error=String(error);report.interrupted=interrupted;report.last=benchRun
    report.marks={...marks}
  }
  await invoke('record_bench',{report})
}
