import assert from 'node:assert/strict'
import {after,test} from 'node:test'
import {setImmediate} from 'node:timers/promises'
import {fileURLToPath} from 'node:url'
import * as T from 'three'
import {createServer} from 'vite'

const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
globalThis.window=new EventTarget()
after(()=>{delete globalThis.window;return server.close()})
const load=path=>server.ssrLoadModule('/frontend/'+path)
const {jobReceiver,progressText}=await load('jobState.ts')
const {reading,weights,bilinear}=await load('data.ts')
const {setClip,visibleHit,pick,lattice}=await load('geometry.ts')
const {buildIndex}=await load('pickIndex.ts')
const {defaultMap,tables,colorIndex}=await load('colormaps.ts')
const {raster}=await load('capture.ts')
const {riskText,fallbackLevel,meshFailure}=await load('meshPolicy.ts')
const {applyKey,applyIntent,validationQueue}=await load('workbench/validation.ts')
const {sameSamples,targetRadius}=await load('report/SweepCharts.tsx')
const {effortCommit}=await load('report/effort.ts')
const {replyBuffer}=await load('report/reply.ts')

test('only the first terminal response closes a matching generation, job and attempt',async()=>{
  const sample=(seq,state='running',patch={})=>({id:'job',state,progress:75,runtime:{
    job_id:'job',attempt_no:3,stage:'solving',outer_iteration:4,outer_max:20,seq,...patch}})
  const values=[],first=sample(5),r=jobReceiver(4,first,0,v=>values.push(v))
  assert.ok(r.accept(4,first,0,10))
  assert.ok(r.sending('pause'))
  assert.equal(r.sending('pause'),false)
  assert.match(progressText(values.at(-1),37000),/正在发送暂停请求.*37 s.*上次通信/)
  assert.equal(r.accept(3,sample(20),1,20),false)
  assert.equal(r.accept(4,{...sample(6),id:'other'},1,21),false)
  assert.equal(r.accept(4,sample(6,'running',{attempt_no:2}),1,22),false)
  assert.equal(r.accept(4,sample(4),2,23),false)
  assert.ok(r.accept(4,sample(6,'running',{pause_requested:true}),3,24))
  r.sending()
  assert.match(progressText(values.at(-1),25),/已请求暂停 · 等待安全点/)
  assert.equal(r.accept(4,sample(6),2,26),false)
  assert.ok(r.accept(4,sample(7,'running',{pause_requested:true}),4,3026))
  assert.match(progressText(values.at(-1),3026),/已等待 3 s · 连接正常/)
  assert.equal(r.sending('pause'),false)
  assert.ok(r.accept(4,sample(7,'running',{pause_requested:true,worker_updated_ms:4250}),5,3030))
  assert.match(progressText(values.at(-1),3030),/已等待 4 s · 连接正常/)
  assert.ok(r.sending('cancel'))
  const completed=sample(7,'completed',{stage:'completed',ready_age_ms:25})
  assert.ok(r.accept(4,completed,30,70))
  assert.equal(r.accept(4,sample(8),35,80),false)
  assert.equal(r.accept(4,completed,35,85),false)
  const end=await r.done
  assert.deepEqual([end.request,end.received,end.job.runtime.ready_age_ms],[30,70,25])
  assert.equal(values.filter(j=>j.state==='completed').length,1)
  assert.match(progressText({...first,started:0,changed:100,contact:37000},37000),/求解中 · 外循环 4\/20 · 已运行 37 s.*连接正常/)
  assert.match(progressText(sample(8,'paused'),90),/已暂停 · 可恢复/)
})

test('consume or discard field descriptors and batch references in groups of at most 64',async()=>{
  const {open,historyFind,historyBatch}=await load('bridge.ts')
  const {loadRun}=await load('workbench/history.ts')
  const calls=[]
  globalThis.document={documentElement:{dataset:{}}}
  window.__TM1_WORKSPACE__='local'
  let live=true
  window.__TAURI_INTERNALS__={invoke:async(method,args)=>{
    calls.push([method,args])
    if(method==='connect')return {hello:{desktop_physics:'hx-v1',phase_v2:true,resources_sha256:'c'.repeat(64)},workspace_id:'local',workspace_mode:'test',generation:13}
    if(method==='history_find')return {job_id:args.jobId}
    if(method==='history_batch')return Object.fromEntries(args.jobIds.map(id=>[id,{job_id:id}]))
    if(method==='describe'){live=false;return {descriptor:{job_id:'x',resource_id:'block'}}}
  }}
  try{
    await open()
    const {threadAction}=await load('report/state.ts')
    assert.deepEqual(threadAction('open',{id:'thread',hash:'latest'}),{kind:'open',id:'thread',expected_hash:'latest'})
    assert.deepEqual(await historyFind('x'),{job_id:'x'})
    assert.equal((await historyBatch([...Array.from({length:130},(_,i)=>String(i)),'0'])).length,130)
    assert.deepEqual(calls.filter(([m])=>m==='history_batch').map(([,a])=>a.jobIds.length),[64,64,2])
    await assert.rejects(loadRun({job:{id:'x'},grid:{dimension:2}},()=>live),/失效/)
    assert.deepEqual(calls.at(-1),['fields',{id:'block',discard:true,generation:13}])
  }finally{delete globalThis.document;delete window.__TAURI_INTERNALS__}
})

test('a vertex cannot change field, phase, result or physical unit without a new projection',()=>{
  const f={result_id:'r',shape:[1,1,1],values:[[300],[330],[359]]}
  const probe=Object.assign([0,0,0],{phase:0,resultId:'r',vertex:{field:'Ta',value:333.2}})
  const pressure={values:[[200000],[130000]],fields:['P_report_A','P_report_B']}
  const speed={values:[[12],[13]],fields:['vmag_A','vmag_B']}
  assert.equal(reading(f,probe,0),333.2)
  for(let i=0;i<100;i++){
    assert.equal(reading(f,probe,i%2,pressure),undefined)
    assert.equal(reading(f,probe,i%2,speed),undefined)
    assert.equal(reading(f,probe,1),undefined)
  }
  probe.vertex={field:'P_report_A',value:189000}
  assert.equal(reading(f,probe,0,pressure),189000)
  assert.equal(reading({...f,result_id:'second'},probe,0,pressure),undefined)
  assert.equal(reading(f,probe,0),undefined)
  delete probe.vertex.field
  assert.equal(reading(f,probe,0,pressure),undefined)
})

test('mesh risks distinguish a high density solid from the sampling cap and never block a fluid',()=>{
  const high={sample_points:2641601,sample_limit:4000000,sample_exceeded:false,high_density_solid:true}
  const grid={mesh_risk:{high}}
  assert.match(riskText(grid,2),/固体相可能超限/)
  for(const phase of [0,1])assert.doesNotMatch(riskText(grid,phase),/超限/)
  high.sample_points=1831800
  assert.doesNotMatch(riskText(grid,2),/禁止|不可用|超过采样/)
  high.sample_points=4525740;high.sample_exceeded=true
  assert.match(riskText(grid,0),/超过采样上限/)
  assert.equal(riskText({},2),'')
  const error='晶格网格超过上限（mesh.too_large · geometry）'
  assert.equal(fallbackLevel(2,error,true),1)
  assert.equal(fallbackLevel(1,error,true),undefined)
  assert.equal(fallbackLevel(1,error),0)
  assert.equal(fallbackLevel(0,error),undefined)
  assert.equal(fallbackLevel(2,error,true,true),undefined)
  for(const message of ['mesh.empty','mesh.corrupt','已断开','mesh.too_large_fake'])assert.equal(fallbackLevel(2,message,true),undefined)
  meshFailure('v1-S-high',error)
  assert.equal(meshFailure('v1-S-high'),error)
  for(const key of ['v2-S-high','v1-A-high','v1-S-medium'])assert.equal(meshFailure(key),undefined)
  meshFailure('v1-S-high',null)
  assert.equal(meshFailure('v1-S-high'),undefined)
  for(let i=0;i<33;i++)meshFailure(String(i),error)
  assert.equal(meshFailure('0'),undefined)
})

function meshGrid(n,layers){
  const count=n*n*layers,positions=new Float32Array(3*count),indices=new Uint32Array(6*(n-1)*(n-1)*layers)
  let cursor=0
  for(let z=0;z<layers;z++)for(let j=0;j<n;j++)for(let i=0;i<n;i++){
    const p=i+n*(j+n*z)
    positions[3*p]=i/(n-1);positions[3*p+1]=j/(n-1);positions[3*p+2]=(z+1)/(layers+1)
    if(!i||!j)continue
    indices[cursor++]=p-n-1;indices[cursor++]=p-1;indices[cursor++]=p
    indices[cursor++]=p-n-1;indices[cursor++]=p;indices[cursor++]=p-n
  }
  return {positions,indices}
}

test('worker transfer advances after detachment and sends only the latest queued click',async()=>{
  assert.throws(()=>buildIndex(new Float32Array(),{length:3*8388608}),/超出内存上限/)
  const {picker}=await load('picker.ts')
  const positions=new Float32Array(1024*1024+2),indices=Uint32Array.of(0,1,2)
  const obj=new T.Mesh(new T.BufferGeometry().setAttribute('position',new T.BufferAttribute(positions,3))
    .setIndex(new T.BufferAttribute(indices,1)))
  const chunks=[],requests=[],pending=[],status=[],hits=[]
  let worker,disposed=false,instance
  window.setTimeout=fn=>{pending.push(fn);return 1}
  globalThis.Worker=class {
    constructor(){worker=this}
    postMessage(data,transfer=[]){
      const copy=structuredClone(data,{transfer})
      if(data.chunk){
        assert.equal(data.chunk.length,0)
        chunks.push([copy.offset,copy.chunk.length])
      }else requests.push(copy)
    }
    terminate(){disposed=true}
  }
  try{
    instance=picker(obj,h=>hits.push(h),s=>status.push(s))
    const click=x=>instance.pick(new T.Ray(new T.Vector3(x,0,0)),new T.Vector4())
    click(1);click(2);click(3)
    for(let i=0;i<4&&pending.length;i++)pending.shift()()
    assert.deepEqual(chunks,[[0,1048576],[1048576,2],[0,3]])
    assert.equal(positions.length,1048578)
    assert.deepEqual(requests,[{vertices:1048578,indices:3},'build'])
    worker.onmessage({data:'ready'})
    assert.deepEqual(status,['正在准备拾取',''])
    assert.equal(requests.length,3)
    assert.equal(requests[2].origin[0],3)
    click(4);click(5)
    worker.onmessage({data:{seq:3}})
    assert.equal(hits.length,0)
    assert.equal(requests[3].origin[0],5)
    instance.cancel()
    worker.onmessage({data:{seq:5}})
    assert.equal(hits.length,0)
    instance.dispose()
    assert.ok(disposed)
  }finally{
    delete globalThis.Worker;delete window.setTimeout
    obj.geometry.dispose();obj.material.dispose()
  }
})

test('the worker matches Three.js face, world point, barycentric reading and clipped depth for 120 rays',async()=>{
  const {positions,indices}=meshGrid(17,5),clip=new T.Vector4()
  const f={result_id:'r',axes:[0,1,2].map(()=>Float64Array.of(0,.3,.8,1)),limits:[0,100]}
  const obj=lattice({positions,indices,descriptor:{domain_m:[1,1,1]},normals:new Float32Array(positions.length),
    scalars:Float32Array.from({length:positions.length/3},(_,i)=>i/64)},clip,f)
  obj.position.set(-.5,-.5,-.5);obj.updateMatrixWorld(true)
  const messages=[]
  globalThis.self={postMessage:value=>messages.push(value)}
  try{
    await load('pick.worker.ts')
    const send=data=>self.onmessage({data})
    send({vertices:positions.length,indices:indices.length})
    for(const array of [positions,indices])for(let offset=0;offset<array.length;offset+=1000)
      send({offset,chunk:array.slice(offset,offset+1000)})
    send('build')
    assert.equal(messages.pop(),'ready')
    let hits=0,misses=0
    for(let i=0;i<120;i++){
      const p=new T.Vector3(i<3?i*.5-.5:(i%11)/9-.55,i<3?0:((i*23)%101)/100-.5,1.1)
      const direction=new T.Vector3(i%3===1?.043:0,i%5===1?-.05:0,-1).normalize()
      const ray=new T.Raycaster(p,direction)
      setClip(clip,i<3?-1:i%4-1,(i%13)/12)
      const expected=visibleHit(ray.intersectObject(obj,false))
      send({seq:i,origin:p.toArray(),direction:direction.toArray(),matrix:obj.matrixWorld.toArray(),clip:clip.toArray()})
      const {seq,result}=messages.pop()
      assert.equal(seq,i)
      assert.equal(result?.face,expected?.faceIndex)
      if(!expected){misses++;continue}
      hits++
      assert.deepEqual(result.point,expected.point.toArray())
      assert.deepEqual(result.weights,expected.barycoord.toArray())
      assert.equal(result.distance,expected.distance)
      const [a,b,c]=indices.slice(3*result.face,3*result.face+3)
      const hit={point:new T.Vector3().fromArray(result.point),object:obj,face:{a,b,c},barycoord:new T.Vector3().fromArray(result.weights)}
      assert.deepEqual(pick(hit,f,'Ta'),pick(expected,f,'Ta'))
    }
    assert.ok(hits>50&&misses>5)
  }finally{delete globalThis.self;obj.geometry.dispose();obj.material.dispose()}
})

test('cached bilinear pixels match nonuniform center weights at every layer and DPI',()=>{
  let allocations=0,output
  const ctx={createImageData(w,h){allocations++;return {data:new Uint8ClampedArray(4*w*h)}},
    putImageData(image){output=new Uint32Array(image.data.buffer)}}
  const axes=[[0,.02,.12,.33,1],[0,.05,.95,1],[0,.1,.2,.3,1]].map(a=>Float64Array.from(a))
  const f={shape:[4,3,4],axes,values:[0,1,2].map(p=>Float64Array.from({length:48},(_,i)=>(i*13+p*71)%173/173))}
  const lut=new Uint32Array(tables[defaultMap].bytes.buffer)
  for(const [w,h] of [[47,15],[94,30]])for(const k of [3,2,0,1])for(let p=0;p<3;p++){
    const limits=p?[.07,.93]:[0,1]
    raster(ctx,f,p,k,f,true,defaultMap,limits,w,h)
    for(let j=0;j<h;j++)for(let i=0;i<w;i++){
      const value=bilinear(f,p,k,weights(axes[0],(i+.5)/w),weights(axes[1],1-(j+.5)/h))
      assert.equal(output[j*w+i],lut[colorIndex(value,limits)])
    }
  }
  assert.equal(allocations,2)
  f.axes[0]=axes[0].slice()
  raster(ctx,f,0,1,f,true,defaultMap,[1,1],94,30)
  assert.equal(allocations,3);assert.ok(output.every(pixel=>pixel===lut[128]))
})

test('a velocity buffer follows the exact slice and keeps the source unchanged',async()=>{
  const {velocityPlane}=await load('arrows.ts')
  const f={shape:[2,2,2]},u=Float64Array.of(0,1,2,3,4,5,6,7),v=u.map(n=>100+n)
  const old=velocityPlane(f,0,[u,v])
  const next=velocityPlane(f,1,[u,v],old)
  assert.equal(next[0],old[0])
  assert.equal(next[1],old[1])
  assert.deepEqual([...next[0]],[1,3,5,7])
  assert.deepEqual([...next[1]],[101,103,105,107])
  assert.equal(u[0],0)
  assert.equal(v[0],100)
})

test('blur flushes the latest revision only and Enter ignores IME, failed and superseded trials',async()=>{
  const intent=applyIntent()
  assert.ok(applyKey({key:'Enter'}))
  for(const patch of [{isComposing:true},{keyCode:229},{key:'Escape'},{ctrlKey:true},{repeat:true},{shiftKey:true}])
    assert.equal(applyKey({key:'Enter',...patch}),false)
  intent.request(17);assert.equal(intent.take(18),false);intent.cancel()
  assert.equal(intent.take(17),false)
  intent.request(19);assert.ok(intent.take(19));assert.equal(intent.take(19),false)
  let release
  const queue=validationQueue(),ran=[]
  queue.schedule(async()=>{ran.push(0);await new Promise(resolve=>{release=resolve})})
  queue.flush()
  for(let i=1;i<=20;i++){queue.schedule(async()=>{ran.push(i)});queue.flush()}
  assert.deepEqual(ran,[0])
  release();await setImmediate()
  assert.deepEqual(ran,[0,20])
  queue.schedule(async()=>ran.push(21));queue.cancel();queue.flush()
  assert.deepEqual(ran,[0,20])
})

test('chart targets stay at least 24 CSS px and selection tracks only identical evidence',()=>{
  for(const w of [240,480,714,930,1600])assert.ok(2*targetRadius(w)*w/1600>=24)
  const before={view_digest:'old',points:Array.from({length:8},(_,index)=>({index,status:'verified',
    sample:{job_id:'job'+index,row_version:index,result_id:'r'+index,expected_sha256:'h'+index,source:{fact_set_id:'s'+index}}}))}
  const after=structuredClone(before)
  after.view_digest='new'
  assert.deepEqual(sameSamples(before,after,[0,2,5,7]),[0,2,5,7])
  after.points[0].status='unavailable'
  after.points[2].sample.row_version++
  after.points[5].sample.expected_sha256='changed'
  assert.deepEqual(sameSamples(before,after,[0,2,5,7]),[7])
})

test('ten keyboard changes write once and a rejected write rolls back to the confirmed stop',async t=>{
  t.mock.timers.enable({apis:['setTimeout']})
  const slider=effortCommit()
  let writes=0,preview=0
  for(let i=1;i<=10;i++){
    preview=i
    slider.submit(async()=>{writes++;return false},()=>{preview=0})
    t.mock.timers.tick(30)
  }
  assert.deepEqual([writes,preview],[0,10])
  t.mock.timers.tick(300);await setImmediate()
  assert.deepEqual([writes,preview],[1,0])
  slider.submit(async()=>{writes++;return true},()=>{preview=-1})
  slider.cancel();t.mock.timers.tick(400)
  assert.deepEqual([writes,preview],[1,0])
  slider.submit(async()=>{writes++;return true},()=>{preview=-1},true)
  await setImmediate();assert.deepEqual([writes,preview],[2,0])
})

test('a burst of approved reply fragments publishes once per frame with a final flush',()=>{
  const jobs=new Map()
  globalThis.requestAnimationFrame=fn=>{jobs.set(1,fn);return 1}
  globalThis.cancelAnimationFrame=id=>jobs.delete(id)
  try{
    const store=replyBuffer(),seen=[],off=store.subscribe(()=>seen.push(store.get()))
    for(let i=0;i<100;i++)store.append('流')
    assert.equal(jobs.size,1);assert.equal(seen.length,0)
    jobs.get(1)();assert.deepEqual(seen,['流'.repeat(100)])
    store.append('量');store.flush();off()
    assert.deepEqual(seen,['流'.repeat(100),'流'.repeat(100)+'量'])
    assert.equal(jobs.size,0)
  }finally{delete globalThis.requestAnimationFrame;delete globalThis.cancelAnimationFrame}
})

if(process.env.TM1_UI_CPU_SAMPLE==='1')test('sample one million vertices and three 500k slices without a WebView',()=>{
  const {positions,indices}=meshGrid(256,16),start=performance.now()
  const index=buildIndex(positions,indices)
  const buildMs=performance.now()-start
  assert.ok(index.bytes<=32*1024*1024)
  const ray={direction:[0,0,-1],matrix:new T.Matrix4().toArray(),clip:[0,0,-1,.5]}
  const report=(name,fn)=>{
    const ms=[]
    for(let i=0;i<35;i++){
      const t=performance.now()
      fn(i)
      if(i>=5)ms.push(performance.now()-t)
    }
    const sorted=ms.toSorted((a,b)=>a-b)
    console.log(JSON.stringify({name,n:30,p50:sorted[14],p95:sorted[28],max:sorted[29],ms}))
  }
  console.log(JSON.stringify({buildMs,vertices:positions.length/3,triangles:indices.length/3,bytes:index.bytes}))
  report('pick',i=>assert.ok(index.intersect({...ray,origin:[.19+i/200,.51,1.5]})))
  const shape=[200,50,50],values=Float64Array.from({length:500000},(_,i)=>i%609/609)
  const f={shape,axes:shape.map(n=>Float64Array.from({length:n+1},(_,i)=>i/n)),values:[values,values,values]}
  const contexts=f.values.map(()=>({createImageData:(w,h)=>({data:new Uint8ClampedArray(4*w*h)}),putImageData(){}}))
  for(const w of [640,1280])report('slice'+w,k=>{
    for(let p=0;p<3;p++)raster(contexts[p],f,p,k,f,true,'Turbo',[0,1],w,w/4)
  })
})

test('only the active child can hand the draft back once, even if cancel wins the poll',async()=>{
  const parent={id:'A',state:'paused',runtime:{job_id:'A',attempt_no:1}}
  const initial={id:'B',state:'running',runtime:{job_id:'B',attempt_no:3,seq:1}}
  for(const state of ['cancelled','failed','interrupted']){
    const values=[],r=jobReceiver(7,initial,0,j=>values.push(j),parent)
    assert.ok(r.accept(7,initial,1,2))
    const terminal={...initial,state,resumeFailed:true,recovery:{reason:state,parent}}
    assert.equal(r.accept(6,terminal,2,3),false)
    assert.equal(r.accept(7,{...terminal,recovery:undefined},2,3),false)
    for(const wrong of [{...parent,id:'C'},{...parent,state:'running'},{...parent,runtime:initial.runtime}]){
      assert.equal(r.accept(7,{...terminal,recovery:{reason:state,parent:wrong}},2,3),false)
    }
    assert.equal(r.accept(7,parent,2,3),false)
    assert.equal(r.accept(7,{...terminal,recovery:{reason:'completed',parent}},2,3),false)
    assert.ok(r.accept(7,terminal,3,4))
    assert.equal((await r.done).job.state,state)
    assert.equal((await r.done).restored.id,'A')
    assert.equal(r.active(),false)
    assert.equal(r.accept(7,initial,2,5),false)
    assert.equal(r.accept(7,terminal,4,6),false)
    assert.deepEqual(values.map(x=>x.id),['B','A'])
    const archived=jobReceiver(7,initial,0,()=>{})
    assert.equal(archived.accept(7,terminal,1,2),false)
    assert.ok(archived.accept(7,{...terminal,recovery:undefined},2,3))
    assert.equal((await archived.done).restored,undefined)
  }
})

test('3D DDA matches brute-force triangle hits on dense, flat, giant-span, grazing and clipped rays',()=>{
  const g=meshGrid(19,6)
  const extraPos=Float32Array.of(
    0,0,.02, 1,0,.02, 0,1,.02,
    0,1,.98, 1,0,.98, 1,1,.98,
    .5,.5,.5, .5,.5,.5, .5,.5,.5
  )
  const positions=new Float32Array(g.positions.length+extraPos.length)
  positions.set(g.positions);positions.set(extraPos,g.positions.length)
  const baseV=g.positions.length/3
  const indices=new Uint32Array(g.indices.length+9)
  indices.set(g.indices)
  indices.set([baseV,baseV+1,baseV+2, baseV+3,baseV+4,baseV+5, baseV+6,baseV+7,baseV+8],g.indices.length)

  const index=buildIndex(positions,indices)
  const world=new T.Matrix4().compose(
    new T.Vector3(-.5,-.5,-.5),
    new T.Quaternion().setFromEuler(new T.Euler(.12,-.08,.05)),
    new T.Vector3(1.2,.8,1.5)
  )
  const local=world.clone().invert(),matrix=world.toArray()

  function bruteForce({origin,direction,clip}){
    const start=new T.Vector3().fromArray(origin)
    const ray=new T.Ray(start.clone(),new T.Vector3().fromArray(direction)).applyMatrix4(local)
    const a=new T.Vector3(),b=new T.Vector3(),c=new T.Vector3(),point=new T.Vector3(),p=new T.Vector3(),w=new T.Vector3()
    let best
    for(let face=0;face<indices.length/3;face++){
      const o=3*face
      a.fromArray(positions,3*indices[o]);b.fromArray(positions,3*indices[o+1]);c.fromArray(positions,3*indices[o+2])
      if(!ray.intersectTriangle(a,b,c,false,point))continue
      p.copy(point).applyMatrix4(world)
      const distance=start.distanceTo(p)
      if(best&&(distance>best.distance||distance===best.distance&&face>=best.face))continue
      const result=p.toArray()
      p.applyMatrix4(local)
      if(Math.fround(p.x*clip[0]+p.y*clip[1]+p.z*clip[2])+clip[3]<0)continue
      T.Triangle.getBarycoord(point,a,b,c,w)
      best={distance,point:result,face,weights:w.toArray()}
    }
    return best
  }

  let hits=0,misses=0,clippedHits=0
  const clip=new T.Vector4()
  for(let i=0;i<240;i++){
    const ox=i<12?((i%4)/3-.5):(((i*37)%101)/90-.56)
    const oy=i<12?(Math.floor(i/4)/2-.5):(((i*53)%103)/90-.56)
    const oz=i%7===0?-1.5:1.5
    const dx=i%5===0?0:((i*17)%29-14)/50
    const dy=i%6===0?0:((i*19)%29-14)/50
    const dz=oz>0?-1:1
    const dir=new T.Vector3(dx,dy,dz).normalize().toArray()
    const axis=i%4-1
    setClip(clip,axis,((i*11)%13)/12)
    const req={seq:i,origin:[ox,oy,oz],direction:dir,matrix,clip:clip.toArray()}
    const got=index.intersect(req),expected=bruteForce(req)
    assert.deepEqual(got,expected,`ray #${i} mismatch`)
    if(expected){hits++;if(axis>=0)clippedHits++}else misses++
  }
  assert.ok(hits>100&&misses>15&&clippedHits>40)

  const flatPos=Float32Array.of(0,0,.5, 1,0,.5, 0,1,.5, 1,1,.5)
  const flatIdx=Uint32Array.of(0,1,2, 1,3,2)
  const flatIndex=buildIndex(flatPos,flatIdx)
  const flatHit=flatIndex.intersect({seq:1,origin:[.75,.75,2],direction:[0,0,-1],matrix:new T.Matrix4().toArray(),clip:[0,0,0,1]})
  assert.equal(flatHit?.face,1)
})

test('effortCommit flush commits pending keyboard changes immediately and rolls back on failure',async t=>{
  t.mock.timers.enable({apis:['setTimeout']})
  const slider=effortCommit()
  let writes=0,value=0,rolled=0
  slider.submit(async()=>{writes++;return false},()=>{value=0;rolled++})
  value=3
  assert.equal(slider.pending(),true)
  const ok=await slider.flush()
  assert.equal(ok,false)
  assert.equal(slider.pending(),false)
  assert.deepEqual([writes,value,rolled],[1,0,1])
  t.mock.timers.tick(500)
  assert.equal(writes,1)
  slider.submit(async()=>{writes++;return true},()=>{rolled++})
  assert.equal(await slider.flush(),true)
  assert.deepEqual([writes,rolled],[2,1])
})

test('3D DDA hits exact last-cell boundary rays on all axes and rejects zero-direction or singular matrices immediately',()=>{
  const h=15/256,a=1/256,z=1/16
  // Construct the exact 12,001-triangle (n=11) last-cell rounding reproducer and permute across all 3 axes.
  function makeBoundaryMesh(permute){
    const verts=[[h-a,0,0],[h,0,0],[h,a,0]]
    const idxs=[0,1,2]
    const nx=100,ny=60
    const base=verts.length
    for(let iy=0;iy<=ny;iy++)for(let ix=0;ix<=nx;ix++)verts.push([ix*a/nx,iy*z/ny,z])
    for(let iy=0;iy<ny;iy++)for(let ix=0;ix<nx;ix++){
      const v0=base+iy*(nx+1)+ix,v1=v0+1,v2=v0+nx+1,v3=v2+1
      idxs.push(v0,v1,v3,v0,v3,v2)
    }
    const positions=new Float32Array(verts.length*3)
    for(let i=0;i<verts.length;i++){
      const p=permute(verts[i])
      positions[3*i]=p[0];positions[3*i+1]=p[1];positions[3*i+2]=p[2]
    }
    return {positions,indices:new Uint32Array(idxs)}
  }
  const xNearHigh=h/11*11,xNearLow=h-xNearHigh
  const perms=[
    {name:'X',p:([x,y,zz])=>[x,y,zz],origin:[xNearHigh,a/4,2*z],dir:[2**-56,0,-1],mirrorOrigin:[xNearLow,a/4,2*z],mirrorDir:[-(2**-56),0,-1]},
    {name:'Y',p:([x,y,zz])=>[zz,x,y],origin:[2*z,xNearHigh,a/4],dir:[-1,2**-56,0],mirrorOrigin:[2*z,xNearLow,a/4],mirrorDir:[-1,-(2**-56),0]},
    {name:'Z',p:([x,y,zz])=>[y,zz,x],origin:[a/4,2*z,xNearHigh],dir:[0,-1,2**-56],mirrorOrigin:[a/4,2*z,xNearLow],mirrorDir:[0,-1,-(2**-56)]},
  ]
  const idMatrix=new T.Matrix4().toArray()
  const centered=new T.Matrix4().makeTranslation(-h/2,-z/2,-z/2)
  const clip=[0,0,0,1]
  for(const spec of perms){
    const {positions,indices}=makeBoundaryMesh(spec.p)
    assert.equal(indices.length/3,12001)
    const index=buildIndex(positions,indices)
    // Identity matrix: exact last-cell boundary ray must hit face 0 at distance 0.125.
    const hit=index.intersect({seq:1,origin:spec.origin,direction:spec.dir,matrix:idMatrix,clip})
    assert.equal(hit?.face,0,`${spec.name}-axis identity boundary miss`)
    assert.ok(Math.abs(hit.distance-2*z)<1e-12)
    // Centered viewport translation: must also hit face 0 at distance 0.125.
    const shiftedOrigin=new T.Vector3().fromArray(spec.origin).applyMatrix4(centered).toArray()
    const hitShifted=index.intersect({seq:2,origin:shiftedOrigin,direction:spec.dir,matrix:centered.toArray(),clip})
    assert.equal(hitShifted?.face,0,`${spec.name}-axis centered boundary miss`)
    assert.ok(Math.abs(hitShifted.distance-2*z)<1e-12)
    // Mirrored mesh on low boundary (x -> h - x) with negative tiny drift (-2^-56).
    const mirrorPos=new Float32Array(positions.length)
    for(let i=0;i<positions.length;i+=3){
      const raw=[positions[i],positions[i+1],positions[i+2]]
      const axis=spec.name==='X'?0:spec.name==='Y'?1:2
      raw[axis]=h-raw[axis]
      mirrorPos[i]=raw[0];mirrorPos[i+1]=raw[1];mirrorPos[i+2]=raw[2]
    }
    const mirrorIndex=buildIndex(mirrorPos,indices)
    const mirrorHit=mirrorIndex.intersect({seq:3,origin:spec.mirrorOrigin,direction:spec.mirrorDir,matrix:idMatrix,clip})
    assert.equal(mirrorHit?.face,0,`${spec.name}-axis mirror low-boundary miss`)
    assert.ok(Math.abs(mirrorHit.distance-2*z)<1e-12)
  }

  // Zero direction inside bounding box, non-finite inputs, and singular matrices must return undefined immediately.
  const {positions,indices}=makeBoundaryMesh(v=>v)
  const index=buildIndex(positions,indices)
  const singular=new T.Matrix4().set(1,0,0,0, 0,0,0,0, 0,0,1,0, 0,0,0,1).toArray()
  const zeroMat=new Array(16).fill(0)
  const t0=performance.now()
  assert.equal(index.intersect({seq:10,origin:[h/2,a/4,z/2],direction:[0,0,0],matrix:idMatrix,clip}),undefined)
  assert.equal(index.intersect({seq:11,origin:[h/2,a/4,z/2],direction:[NaN,0,-1],matrix:idMatrix,clip}),undefined)
  assert.equal(index.intersect({seq:12,origin:[Infinity,0,0],direction:[0,0,-1],matrix:idMatrix,clip}),undefined)
  assert.equal(index.intersect({seq:13,origin:[h/2,a/4,2*z],direction:[0,0,-1],matrix:singular,clip}),undefined)
  assert.equal(index.intersect({seq:14,origin:[h/2,a/4,2*z],direction:[0,0,-1],matrix:zeroMat,clip}),undefined)
  assert.ok(performance.now()-t0<20,'degenerate rays and singular matrices must exit immediately')
})
