// Run without a WebView.
import {fileURLToPath} from 'node:url'
import {after, test} from 'node:test'
import assert from 'node:assert/strict'
import * as T from 'three'
import {createServer} from 'vite'

const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,esbuild:{jsx:'automatic'},server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {legendStops,raster}=await server.ssrLoadModule('/frontend/capture.ts')
const {arrows,arrowLines,velocityPlane}=await server.ssrLoadModule('/frontend/arrows.ts')
const {rasterCells,tickLabels,unpackGroup}=await server.ssrLoadModule('/frontend/scalars.ts')
const {maps,defaultMap,tables,colorIndex,extent}=await server.ssrLoadModule('/frontend/colormaps.ts')
const {axisTarget,guides,projectAxis}=await server.ssrLoadModule('/frontend/guides.ts')
const {flowSymbol,leaders,crosses,overlap,portArrow}=await server.ssrLoadModule('/frontend/leaders.ts')
const {contactShadow,gridMaterial,lattice,pick,planes,setClip,setScale,updateGridScalars,updateLatticeScalars,visibleHit}=await server.ssrLoadModule('/frontend/geometry.ts')
const {scalePoint,pressure,reading,cell}=await server.ssrLoadModule('/frontend/data.ts')
const {relative}=await server.ssrLoadModule('/frontend/dpi.ts')
const {section,levels}=await server.ssrLoadModule('/frontend/sections.ts')
const {fields,candidate}=await server.ssrLoadModule('/frontend/workbench/caseDraft.ts')
const {default:templates}=await import('../fixtures/templates.json',{with:{type:'json'}})
const {compact}=await server.ssrLoadModule('/frontend/workbench/SetupInspector.tsx')

test('compact inputs never change the raw request',()=>{
  const form={tpms:'Gyroid',nx:'92',ny:'14',nz:'10',ta:'422.0583382933427',tb:'300.03908245097393',ua:'22.059876',ub:'.1337456'}
  const config=templates.find(t=>t.id==='shanghai-3d').config
  const before=candidate({config,raw:form})
  assert.deepEqual(['ta','tb','ua','ub'].map(k=>compact(form[k],k[0]==='t'?'K':'m/s')),['422.06','300.04','22.06','0.1337'])
  assert.equal(compact('7','mm'),'7');assert.equal(compact('','mm'),'')
  assert.deepEqual(candidate({config,raw:form}),before);assert.equal(before.fluid_A.T_in_K,422.0583382933427)
  assert.equal(before.fluid_B.u_mps,.1337456)
  assert.deepEqual(candidate({config,raw:{}}),config)
})

test('draft patches keep the file grid, precision, solver, ports and flow targets',()=>{
  const config=structuredClone(templates.find(t=>t.id==='shanghai-2d').config)
  config.solver.outer_tol_K=0.0009876543210987654
  config.fluid_B.mass_flow_kg_s=0.123
  const saved=structuredClone(config)
  assert.equal(fields(config).ub,0.123)
  const changed=candidate({config,raw:{tpms:'Diamond',ub:'0.445'}})
  assert.deepEqual(changed,{...saved,geometry:{...saved.geometry,tpms:'Diamond'},
    fluid_B:{...saved.fluid_B,mass_flow_kg_s:0.445}})
  assert.deepEqual(saved,config)
  for (const raw of [{wall:''},{nx:'1.5'},{ta:'9007199254740993'},{nz:'1'},{cell:'-'}])
    assert.throws(()=>candidate({config,raw}))
})

test('both signed wall contours use the model coefficients and the actual face phase',async()=>{
  const {default:model}=await import('../../src/tm1/model_configs/model_parameters_v1.json',{with:{type:'json'}})
  for(const topology of ['Gyroid','Diamond']){
    const [a,b]=model.geometry.level_set_coefficients[topology],r=.6/7,c=a*r+b*r*r
    assert.deepEqual(levels(topology,7,.6,.01),[.01-c,.01+c])
    for(const [u,v] of [[0,1],[0,2],[2,1]]){
      const pair=section(topology,7,.6,u,v,0)
      assert.equal(new Set(pair).size,2);assert.ok(pair.every(d=>d.startsWith('M')))
      assert.notDeepEqual(pair,section(topology,7,.6,u,v,1.1))
      assert.notDeepEqual(pair,section(topology,7,.7,u,v,0))
    }
  }
})

test('each arrow stays outside the frame on its physical port centerline',()=>{
  const corners=Array.from({length:8},(_,i)=>[i&1?500:100,i&2?300:100])
  const ports=[{x:100,y:200,dx:1,dy:0,inlet:true},{x:500,y:200,dx:1,dy:0,inlet:false},
    {x:440,y:100,dx:0,dy:1,inlet:true},{x:160,y:300,dx:0,dy:1,inlet:false}]
  const arrows=ports.map(p=>portArrow(p,corners))
  assert.deepEqual(arrows.map(a=>a.transform),['translate(44,200) rotate(0) scale(1)','translate(518,200) rotate(0) scale(1)',
    'translate(440,44) rotate(90) scale(1)','translate(160,318) rotate(90) scale(1)'])
  assert.ok(arrows.every(a=>!overlap(a.bounds,[100,100,500,300])))
  assert.deepEqual(portArrow({...ports[0],x:140},corners),arrows[0])
})

test('leaders clear the bottom clip bar and adjacent controls',()=>{
  for(const w of [894,1073,640,629,721,1962]){
    const h=417,d=w<920?150:202,y=h-(w<920?46:10)
    const reserved=[[12,h-(w<720?125:98),w<720?102:w<760?202:210,h-10],[w/2-d,y-41,w/2+d,y],[w-104,.17*h,w-12,.83*h]]
    assert.ok(reserved.every((r,i)=>!reserved.slice(i+1).some(b=>overlap(r,b))))
    const ports=[{x:w/2,y:290,dx:0,dy:20,inlet:false,height:32}]
    const [slot]=leaders(ports,w,h,[[0,0],[w,300]],reserved)
    assert.ok(slot&&reserved.every(b=>!overlap(b,slot.label)&&!crosses([w/2,290],slot.k,b)&&!crosses(slot.k,slot.e,b)))
  }
})
const {trilinearSampleCellField,buildProjectionPlan,projectCellField,ProjectionCache}=await server.ssrLoadModule('/frontend/recolor.ts')

test('precomputed double weights preserve a one-ULP display difference and degenerate strides',()=>{
  const edges=[[0,.001,.002],[0,1],[0,1]].map(a=>new Float64Array(a))
  const points=new Float32Array([.000512,.5,.5,-1,1,1,2,0,0])
  const values=new Float64Array([300,317]),out=new Float32Array(3)
  const plan=buildProjectionPlan(edges,points)
  assert.equal(plan.bytes,28*3)
  assert.ok(plan.base instanceof Int32Array)
  for(const w of [plan.wx,plan.wy,plan.wz])assert.ok(w instanceof Float64Array)
  assert.equal(plan.dy,0);assert.equal(plan.dz,0)
  assert.equal(projectCellField(plan,values,out,300),out)
  assert.equal(new Uint32Array(out.buffer)[0],1045488991)
  assert.deepEqual([...out.slice(1)],[0,17])
  const before=points.slice(),v=new Float64Array([300.000001,300.000002])
  assert.equal(trilinearSampleCellField(v,edges,points,out,300)[1],Math.fround(v[0]-300))
  assert.deepEqual(points,before)
  const other=[[0,.0005,.002],...edges.slice(1)].map(a=>new Float64Array(a))
  assert.notEqual(trilinearSampleCellField(values,edges,points)[0],trilinearSampleCellField(values,other,points)[0])
  assert.throws(()=>projectCellField(plan,values,new Float32Array(2),0))
  assert.throws(()=>buildProjectionPlan(Array(3).fill(new Float64Array(2001)),points),/索引越界/)
})

test('the plan cache retains the three latest mesh identities for a fixed grid',()=>{
  const cache=new ProjectionCache(),points=new Float32Array([.1,.2,.3])
  const first=cache.get(1,axes,points)
  cache.get(2,axes,points);cache.get(3,axes,points)
  assert.equal(cache.get(1),first)
  cache.get(4,axes,points)
  assert.deepEqual(cache.keys,[3,1,4])
  assert.throws(()=>cache.get(2))
})

test('the projection queue drops stale work and transfers only dedicated buffers',async()=>{
  const requests=[],committed=[]
  let client,terminated=false,queue
  const scope={postMessage(data,options){client.onmessage({data:structuredClone(data,options)})}}
  class Port{
    constructor(){client=this}
    postMessage(data,transfer){requests.push(structuredClone(data,{transfer}))}
    terminate(){terminated=true}
  }
  const globals={window:{addEventListener(){}},self:scope,Worker:Port}
  const original=Object.fromEntries(Object.keys(globals).map(k=>[k,Object.getOwnPropertyDescriptor(globalThis,k)]))
  Object.assign(globalThis,globals)
  try{
    await server.ssrLoadModule('/frontend/recolor.worker.ts')
    const {projectionQueue}=await server.ssrLoadModule('/frontend/mesh.ts')
    queue=projectionQueue(f)
    const wire=new Float32Array([0,0,0,1,1,1,42,43,44,45])
    const points=wire.subarray(0,6),values=f.values[0],saved=values.slice()
    const commit=result=>committed.push(result.out.slice())
    const cancel=queue.project(points,values,0,commit)
    cancel()
    queue.project(points,values,1,commit)
    queue.project(points,values,2,commit)
    assert.equal(requests.length,1)
    scope.onmessage({data:requests.shift()})
    assert.equal(committed.length,0)
    assert.equal(requests.length,1)
    const latest=requests.shift()
    assert.equal(latest.origin,2)
    assert.equal(latest.positions,undefined)
    assert.equal(latest.values,undefined)
    assert.ok(latest.out instanceof Float32Array)
    scope.onmessage({data:latest})
    assert.deepEqual(committed,[trilinearSampleCellField(values,axes,points,undefined,2)])
    queue.project(points,values.slice(),0,commit)
    assert.equal(requests[0].positions,undefined)
    assert.deepEqual(requests[0].values,saved)
    queue.dispose()
    scope.onmessage({data:requests.shift()})
    assert.equal(committed.length,1)
    assert.equal(terminated,true)
    assert.deepEqual(values,saved)
    assert.deepEqual([...wire],[0,0,0,1,1,1,42,43,44,45])
  }finally{
    if(!terminated)queue?.dispose()
    for(const [key,descriptor] of Object.entries(original)){
      if(descriptor)Object.defineProperty(globalThis,key,descriptor)
      else delete globalThis[key]
    }
  }
})

test('group decoding binds the run, axes, shape and byte count, including signed zero',()=>{
  const run={...f,job_id:'j',result_id:'r'},raw=new Float64Array([...axes[0],...axes[1],...axes[2],...f.values[0],...f.values[0]])
  const d={format:'tm1.field-block/1',job_id:'j',result_id:'r',group:'pressure',cell_shape:f.shape,byte_length:raw.byteLength,
    edges:[0,32,56].map((offset_bytes,i)=>({axis:'xyz'[i],offset_bytes})),
    fields:['A','B'].map((s,i)=>({name:'P_report_'+s,offset_bytes:80+96*i,provenance:'stored'}))}
  const unpack=(patch={})=>unpackGroup(run,'pressure',{...d,...patch},raw.buffer)
  assert.deepEqual(unpack().values,[f.values[0],f.values[0]])
  for(const patch of [{job_id:'other'},{result_id:'old'},{format:'tm1.field-block/0'},{group:'speed'},
    {cell_shape:[2,2,3]},{byte_length:raw.byteLength+8},{fields:[...d.fields].reverse()}])assert.throws(()=>unpack(patch))
  raw[0]=-0;assert.throws(()=>unpack());raw[0]=0;raw[8]+=Number.EPSILON;assert.throws(()=>unpack())
})

test('8 MPa with a 100 Pa span retains sub-Pa differences in shell and lattice buffers',()=>{
  const pa=Float64Array.from([7999950,8000000,8000000.0625,8000050]),origin=pa[0]
  const g={shape:[2,2,1],axes:[[0,.5,1],[0,.5,1],[0,1]].map(a=>new Float64Array(a)),values:[pa],limits:[origin,pa[3]]}
  assert.equal(Math.fround(pa[1]),Math.fround(pa[2]))
  const mat=gridMaterial(g),tex=mat.uniforms.cells.value
  const relative=updateGridScalars(mat,pa,origin)
  assert.deepEqual([...relative],[0,50,50.0625,100]);updateGridScalars(mat,pa,8000000)
  assert.equal(tex,mat.uniforms.cells.value);assert.equal(relative[2],.0625)
  const data={positions:new Float32Array([0,0,.5,1,0,.5,0,1,.5]),normals:new Float32Array(9),indices:new Uint32Array([0,1,2]),descriptor:{domain_m:[1,1,1]},scalars:new Float32Array(3)}
  const obj=lattice(data,new T.Vector4(),g)
  for(const base of [origin,8000000]){
    updateLatticeScalars(obj,data,g,pa,base)
    assert.equal(probe(obj,.25,.125).vertex.value,.625*pa[0]+.25*pa[2]+.125*pa[1])
  }
  mat.dispose();obj.material.dispose();obj.geometry.dispose()
})

test('physical ticks remain distinct at small spans and center constant values',()=>{
  for(const limits of [[101260,102010],[7999950,8000050],[8e6,8e6+.001]]){
    const labels=tickLabels('pressure',limits,4)
    assert.equal(new Set(labels).size,5);assert.ok(+labels[0]>+labels[4])
  }
  assert.deepEqual(tickLabels('speed',[.1,.1],0),['0.10']);assert.equal(colorIndex(.1,[.1,.1]),128)
})

test('raw pixels match the rounded cell rectangles on nonuniform grids and collapsed cells',()=>{
  const axes=[[0,.001,.19,.5,.99,1],[-1,-.5,.7,1]].map(a=>new Float64Array(a))
  const g={axes,shape:[5,3,2]},values=Float64Array.from({length:30},(_,i)=>i)
  for(const [w,h] of [[7,5],[240,66],[1301,300]])for(const map of maps){
    const lut=new Uint32Array(tables[map].bytes.buffer)
    const pixels=new Uint32Array(w*h),expected=new Uint32Array(w*h)
    rasterCells(g,1,values,[0,29],lut,pixels,w,h)
    const x=axes[0].map(v=>Math.round(v*w)),y=axes[1].map(v=>Math.round((1-(v+1)/2)*h))
    for(let i=0;i<5;i++)for(let j=0;j<3;j++){
      const rgba=lut[colorIndex(values[6*i+2*j+1],[0,29])]
      for(let t=y[j+1];t<y[j];t++)for(let s=x[i];s<x[i+1];s++)expected[t*w+s]=rgba
    }
    assert.deepEqual(pixels,expected)
  }
})

test('XY arrows retain only the selected plane when a velocity volume leaves the cache',()=>{
  const u=new Float64Array([1,2,3,4,5,6,7,8]),v=u.map(n=>-n)
  const [x,y]=velocityPlane({shape:[2,2,2]},1,[u,v])
  assert.notEqual(x.buffer,u.buffer)
  assert.notEqual(y.buffer,v.buffer)
  assert.deepEqual([...x],[2,4,6,8])
  assert.deepEqual([...y],[-2,-4,-6,-8])
  const flat=velocityPlane({shape:[2,4]},0,[u,v])
  assert.equal(flat[0],u)
  assert.equal(flat[1],v)
})

test('sparse arrows use signed XY components, real centers, CSS spacing and the selected slice',()=>{
  for(const [nx,ny] of [[121,28],[132,31]]){
    const axes=[nx,ny].map(n=>Float64Array.from({length:n+1},(_,i)=>i/n))
    const g={axes,shape:[nx,ny,2]},u=new Float64Array(nx*ny*2),v=u.slice()
    for(let i=1;i<u.length;i+=2){u[i]=-3;v[i]=4}
    const draw=k=>arrows(g,velocityPlane(g,k,[u,v]),540,135,5)
    assert.equal(draw(0).length,0)
    const items=draw(1);assert.equal(items.length,36)
    for(const {x,y,dx,dy,index} of items){
      assert.ok(Math.abs(x-(Math.floor(index/ny)+.5)*540/nx)<1e-10)
      assert.ok(Math.abs(y-135+(index%ny+.5)*135/ny)<1e-10)
      assert.equal(dx,-.6);assert.equal(dy,-.8)
    }
    const row=items.filter(a=>a.y===items[0].y)
    assert.equal(row.length,12)
    for(let i=1;i<row.length;i++)assert.ok(Math.abs(row[i].x-row[i-1].x-45)<5)
    for(const width of [940,1300,2560]){
      const wide=arrows(g,velocityPlane(g,1,[u,v]),width,width/4,5)
      assert.equal(new Set(wide.map(a=>a.x)).size,20)
      assert.equal(new Set(wide.map(a=>a.y)).size,5)
      assert.equal(wide.length,100)
    }
    assert.doesNotMatch(arrowLines(items),/NaN|Infinity/)
    u.fill(5e-12);v.fill(0);assert.equal(draw(1).length,0)
  }
})
const axes=[[0,.125,.5,1],[0,.25,1],[0,.75,1]].map(a=>new Float64Array(a))
const f={axes,shape:[3,2,2],values:[Float64Array.from({length:12},(_,i)=>300+i)],limits:[300,311]}
function probe(obj,x,y){
  const group=new T.Group()
  group.position.set(-.5,-.5,-.5);group.add(obj);group.updateMatrixWorld(true)
  const ray=new T.Raycaster(new T.Vector3(x-.5,y-.5,2),new T.Vector3(0,0,-1))
  const [hit]=ray.intersectObject(obj)
  assert.ok(hit)
  return pick(hit,f,'Ta')
}

test('scientific tables clamp and round sRGB samples, including a constant field',()=>{
  assert.equal(defaultMap,'Turbo')
  assert.deepEqual(maps,['Turbo','Coolwarm','Viridis','Plasma','Inferno'])
  assert.deepEqual([...tables.Plasma.bytes.slice(0,4)],[13,8,135,255])
  assert.deepEqual([...tables.Plasma.bytes.slice(-4)],[240,249,33,255])
  for(const name of maps){
    const {bytes,css}=tables[name]
    assert.equal(bytes.length,1024);assert.equal(css.length,256)
    for(let i=0;i<256;i++)assert.equal(bytes[4*i+3],255)
  }
  assert.deepEqual([...tables.Coolwarm.bytes.slice(0,4)],[59,76,192,255])
  assert.deepEqual([...tables.Coolwarm.bytes.slice(508,516)],[220,220,221,255,222,220,219,255])
  assert.deepEqual([...tables.Coolwarm.bytes.slice(-4)],[180,4,38,255])
  const limits=extent(new Float64Array([309,300,310,304]))
  assert.deepEqual(limits,[300,310])
  assert.deepEqual([290,300,305,310,320].map(t=>colorIndex(t,limits)),[0,0,128,255,255])
  assert.equal(colorIndex(5,[5,5]),128)
})

test('changing the scale updates the LUT in place without touching grid data',()=>{
  const mat=gridMaterial(f,0),{lut,cells,limits}=mat.uniforms,tex=lut.value,grid=cells.value
  assert.equal(tex.image.data,tables.Turbo.bytes)
  assert.equal(tex.colorSpace,T.SRGBColorSpace);assert.equal(tex.minFilter,T.NearestFilter)
  assert.equal(tex.generateMipmaps,false);assert.equal(mat.toneMapped,false)
  setScale(mat,'Inferno',[301,303]);const version=tex.version
  assert.equal(lut.value,tex);assert.equal(tex.image.data,tables.Inferno.bytes)
  assert.deepEqual(limits.value.toArray(),[0,2]);assert.equal(cells.value,grid)
  setScale(mat,'Inferno',[300,311]);assert.equal(tex.version,version)
  let released=false;tex.addEventListener('dispose',()=>{released=true});mat.dispose();assert.ok(released)
})

test('the six exterior faces follow winding and axis order',()=>{
  const g=planes(f),{position,normal}=g.attributes
  assert.equal(position.count,36)
  for(let i=0;i<position.count;i+=3){
    const n=new T.Vector3().fromBufferAttribute(normal,i),axis=Math.floor(i/12)
    assert.equal(n.getComponent(axis),i%12<6?-1:1)
    const tri=new T.Triangle().setFromAttributeAndIndices(position,i,i+1,i+2)
    assert.equal(tri.getNormal(new T.Vector3()).dot(n),1)
  }
  g.dispose()
})

test('temperature endpoints clamp without expanding the LUT; probes retain the selected source',()=>{
  const limits=[300,418]
  assert.deepEqual(scalePoint(422,limits),{y:0,outside:'超上限'})
  assert.deepEqual(scalePoint(299,limits),{y:100,outside:'低于下限'})
  assert.deepEqual(scalePoint(300,[300,300]),{y:50,outside:''})
  assert.deepEqual(scalePoint(359,limits),{y:50,outside:''})
  const p=Object.assign([0,0,0],{phase:1}),f={values:[[300],[301]],shape:[1,1]}
  assert.equal(reading(f,p),301);p.vertex={value:301.25};assert.equal(reading(f,p),301.25)
})
test('pressure labels use kPa without zeroing small drops',()=>{
  assert.deepEqual([24257.98,721.44,0.0001,0,null].map(pressure),['24.258 kPa','0.721 kPa','1e-7 kPa','0 kPa','—'])
})
test('overlapping axial ports use separate labels and avoid controls',()=>{
  const ports=[true,false].map(inlet=>({x:200,y:150,dx:0,dy:0,inlet,width:60,height:35}))
  const gizmo=[7,209,201,295],scale=[295,15,393,285]
  for(const reserved of [[gizmo],[gizmo,scale]]){
    const slots=leaders(ports,400,300,[[120,65],[280,235]],reserved)
    assert.ok(!overlap(slots[0].label,slots[1].label))
    for(const {k,e,label} of slots)for(const rect of reserved){
      assert.ok(Math.abs(Math.abs(k[0]-e[0])-14)<1e-12);assert.equal(k[1],e[1]);assert.ok(label[3]-label[1]>=35)
      assert.ok(!overlap(label,rect)&&!crosses([200,150],k,rect)&&!crosses(k,e,rect))
    }
  }
  assert.equal(flowSymbol(0,0,true),'⊙');assert.equal(flowSymbol(0,0,false),'⊗')
  assert.equal(flowSymbol(3,0,true,'⊙'),'⊙');assert.equal(flowSymbol(10,10.2,false,'→'),'→')
  assert.equal(flowSymbol(-10,0,false),'←');assert.equal(flowSymbol(0,-10,false),'↑')
  assert.equal(flowSymbol(0,10,false),'↓')
})

test('gizmo axes follow the camera and the front pole flips to its hidden antipode',()=>{
  const camera=new T.OrthographicCamera(),p=new T.Vector3()
  camera.up.set(0,0,1)
  function look(x,y,z){
    camera.position.set(x,y,z);camera.lookAt(0,0,0);camera.updateMatrixWorld()
  }
  look(1,-1,1)
  for(const [i,axis] of ['X','Y','Z'].entries()){
    projectAxis(camera,i,p)
    assert.ok(Math.abs(p.z-(i===1?-1:1)/Math.sqrt(3))<1e-12)
    assert.ok(Math.abs(Math.hypot(p.x,p.y)-31*Math.sqrt(2/3))<1e-12)
    assert.equal(axisTarget('+'+axis,p.z),'+'+axis)
    assert.equal(axisTarget('-'+axis,-p.z),'-'+axis)
  }
  assert.ok(p.y<0)
  for(const [i,axis] of ['X','Y','Z'].entries())for(const sign of [1,-1]){
    look(i===0?sign:0,i===1?sign:i===2?-1e-6:0,i===2?sign:0)
    projectAxis(camera,i,p)
    assert.ok(Math.hypot(p.x,p.y)<.001)
    const front=(sign>0?'+':'-')+axis,back=(sign>0?'-':'+')+axis
    assert.equal(axisTarget(front,sign*p.z),back)
    assert.equal(axisTarget(back,-sign*p.z),undefined)
  }
})

test('port outlines toggle in place without spare slice frames',()=>{
  const h=guides({domain_m:[1,1,1],ports:['inlet','outlet'].map((role,i)=>({side:'A',role,flow_direction:[1,0,0],
    physical_opening:{center_m:[i,.5,.5],ranges_m:{y:[0,1],z:[0,1]}}}))})
  const frame=h.lines.geometry,rgba=frame.attributes.color
  assert.ok(h.lines.isLineSegments);assert.equal(frame.attributes.position.count,24+2*8)
  assert.deepEqual(h.ports.map(p=>p.center.toArray()),[[0,.5,.5],[1,.5,.5]])
  h.update(false);assert.equal(h.lines.geometry,frame)
  assert.ok(rgba.getW(0)>0);assert.equal(rgba.getW(24),0)
  h.update(true);assert.ok(rgba.getW(24)>.97)
  let released=false;frame.addEventListener('dispose',()=>{released=true})
  h.dispose();assert.ok(released)
})

test('nonuniform cell centers, interior, outer clamps and singleton axes',()=>{
  const points=new Float32Array([.3125,.125,.875, .1875,.375,.625, -1,2,0, .75,.625,.375, .01,.25,.99])
  assert.deepEqual(trilinearSampleCellField(f.values[0],axes,points),new Float32Array([305,303.5,302,310,301.5]))
  const single=[axes[0],new Float64Array([0,1]),new Float64Array([0,1])]
  assert.deepEqual(trilinearSampleCellField(new Float64Array([1,2,4]),single,points),new Float32Array([2,1.5,1,4,1]))
})

test('recolor updates the live probe and preserves geometry, material and wire scalars',()=>{
  const positions=new Float32Array([0,0,.5,1,0,.5,0,1,.5]),scalars=trilinearSampleCellField(f.values[0],axes,positions)
  const data={positions,normals:new Float32Array(9),indices:new Uint32Array([0,1,2]),descriptor:{field:'Ta',domain_m:[1,1,1]},scalars}
  const obj=lattice(data,new T.Vector4(),f),{geometry,material}=obj,attr=geometry.getAttribute('scalar'),array=attr.array
  const original=scalars.slice(),before=probe(obj,.25,.125).vertex.value
  assert.notEqual(array.buffer,scalars.buffer)
  updateLatticeScalars(obj,data,f,f.values[0].map(v=>v+10),310)
  assert.equal(probe(obj,.25,.125).vertex.value,before+10)
  assert.deepEqual(scalars,original);assert.equal(data.descriptor.field,'Ta')
  updateLatticeScalars(obj,data,f,f.values[0],0)
  assert.equal(obj.geometry,geometry);assert.equal(obj.material,material)
  assert.equal(geometry.getAttribute('scalar'),attr);assert.equal(attr.array,array);assert.equal(attr.version,2)
  assert.deepEqual(array,original);assert.equal(probe(obj,.25,.125).vertex.value,before)
  const projected=trilinearSampleCellField(f.values[0],axes,positions,undefined,300)
  updateLatticeScalars(obj,data,f,f.values[0],300,projected)
  assert.equal(geometry.getAttribute('scalar'),attr);assert.equal(attr.array,array)
  assert.deepEqual(array,projected);assert.notEqual(array.buffer,projected.buffer)
  assert.equal(probe(obj,.25,.125).vertex.value,before)
  geometry.dispose();material.dispose()
})

test('shell picks half-open nonuniform cells, including the maximum corner',()=>{
  const material=gridMaterial(f),obj=new T.Mesh(planes(f),material)
  updateGridScalars(material,f.values[0],0)
  assert.deepEqual(probe(obj,.125,.25).slice(),[1,1,1])
  assert.deepEqual(probe(obj,.124,.24).slice(),[0,0,1])
  assert.deepEqual(probe(obj,1,1).slice(),[2,1,1])
  assert.equal(material.uniforms.cells.value.image.data[10+11],311)
  let released=false
  material.uniforms.cells.value.addEventListener('dispose',()=>{released=true})
  obj.geometry.dispose();material.dispose();assert.ok(released)
})

test('CSS picks select the same 2D and 3D cells at 150% and 200% scale',()=>{
  const obj=new T.Mesh(planes(f),gridMaterial(f,0))
  const camera=new T.OrthographicCamera(0,1,1,0,.1,5);camera.position.z=2;camera.updateMatrixWorld()
  for(const scale of [1.5,2]){
    const [x,y]=relative({clientX:360/scale,clientY:780/scale},{left:60/scale,top:80/scale,width:1200/scale,height:800/scale})
    assert.deepEqual([cell(axes[0],x),cell(axes[1],y)],[1,0])
    const ray=new T.Raycaster();ray.setFromCamera(new T.Vector2(2*x-1,2*y-1),camera)
    assert.deepEqual(pick(ray.intersectObject(obj)[0],f,'Ta').slice(),[1,0,1])
  }
  obj.geometry.dispose();obj.material.dispose()
})

test('clipping skips the near face, picks the nearest retained back face and rejects an empty ray',()=>{
  const positions=new Float32Array([0,0,.8,1,0,.8,0,1,.8, 0,0,.3,0,1,.3,1,0,.3, 0,0,.1,1,0,.1,0,1,.1])
  const obj=lattice({positions,normals:new Float32Array(27),indices:new Uint32Array([0,1,2,3,4,5,6,7,8]),
    descriptor:{domain_m:[1,1,1]},scalars:new Float32Array([320,320,320,310,310,310,300,300,300])},new T.Vector4(),f)
  obj.position.set(-.5,-.5,-.5);obj.updateMatrixWorld()
  const hits=new T.Raycaster(new T.Vector3(-.25,-.375,2),new T.Vector3(0,0,-1)).intersectObject(obj)
  assert.equal(hits.length,3)
  const plane=obj.material.uniforms.uClip.value
  assert.equal(obj.material.side,T.DoubleSide);assert.equal(visibleHit(hits),hits[0])
  setClip(plane,2,.3);assert.equal(plane.w,Math.fround(.3))
  assert.equal(visibleHit(hits),hits[1]);assert.ok(hits[1].face.normal.z<0)
  const p=pick(hits[1],f,'Ta');assert.equal(p.vertex.value,310);assert.deepEqual(p.slice(),[1,0,0])
  setClip(plane,2,.05);assert.equal(visibleHit(hits),undefined)
  setClip(plane,1,.126);assert.equal(visibleHit(hits),undefined)
  setClip(plane,1,.125);assert.equal(visibleHit(hits),hits[0])
  setClip(plane,0,.24);assert.equal(visibleHit(hits),undefined)
  setClip(plane,-1,0);assert.equal(visibleHit(hits),hits[0])
  assert.deepEqual(obj.material.uniforms.domain.value.toArray(),[1,1,1])
  for(const term of ['gl_FrontFacing','discard','smoothstep','reflect','colorAt(value)'])assert.ok(obj.material.fragmentShader.includes(term))
  obj.geometry.dispose();obj.material.dispose()
})

test('contact shadow faces up below the domain and consumes no texture or depth writes',()=>{
  const clip=new T.Vector4(),shadow=contactShadow([2,3,4],clip),{geometry,material}=shadow
  assert.deepEqual(shadow.position.toArray(),[1,1.5,-.48]);assert.equal(geometry.index.count,6)
  assert.equal(geometry.attributes.normal.getZ(0),1);assert.equal(material.side,T.FrontSide)
  assert.equal(material.transparent,true);assert.equal(material.depthWrite,false)
  assert.equal(material.uniforms.uClip.value,clip);assert.doesNotMatch(material.fragmentShader,/sampler/)
  assert.ok(Object.values(material.uniforms).every(u=>!u.value.isTexture))
  geometry.dispose();material.dispose()
})

test('indexed lattice probes interpolate vertex kelvin, not cell or palette values',()=>{
  const obj=lattice({positions:new Float32Array([0,0,.5,1,0,.5,0,1,.5]),normals:new Float32Array([0,0,1,0,0,1,0,0,1]),
    descriptor:{domain_m:[1,1,1]},indices:new Uint32Array([0,1,2]),scalars:new Float32Array([300,304,308])},new T.Vector4(),f)
  const p=probe(obj,.25,.125)
  assert.deepEqual(p.world,[.25,.125,.5]);assert.deepEqual(p.slice(),[1,0,0])
  assert.deepEqual(p.vertex,{field:'Ta',value:302,indices:[0,1,2],weights:[.625,.25,.125]});assert.equal(f.values[0][4],304)
  obj.geometry.dispose();obj.material.dispose()
})

test('PNG constant fields have a single tick and solid midpoint color at every sample',()=>{
  const f={axes:[Float64Array.of(0,.2,1),Float64Array.of(0,1)],shape:[2,1]}
  const values=[Float64Array.of(333,333)]
  assert.deepEqual(legendStops('temperature',[333,333]),['333.0'])
  for(const smooth of [false,true]){
    let pixels
    const ctx={createImageData:(w,h)=>({data:new Uint8ClampedArray(w*h*4)}),
      putImageData:image=>{pixels=new Uint32Array(image.data.buffer)}}
    raster(ctx,f,0,0,{values},smooth,'Turbo',[333,333],37,21)
    assert.equal(pixels.length,37*21)
    assert.ok(pixels.every(v=>v===new Uint32Array(tables.Turbo.bytes.buffer)[128]))
  }
})

test('high-to-low downgrade evicts stale Float64 ProjectionPlan and drops mismatched output buffers',async()=>{
  const {rasterPlan}=await server.ssrLoadModule('/frontend/scalars.ts')
  // Non-smooth mode skips smooth weight allocation; smooth mode constructs lazily and handles NaN identically.
  const field2d={axes:[Float64Array.of(0,.25,1),Float64Array.of(0,.5,1)],shape:[2,2]}
  const plan=rasterPlan(field2d,40,20)
  const lut=new Uint32Array(tables.Turbo.bytes.buffer),pixels=new Uint32Array(40*20)
  rasterCells(field2d,0,Float64Array.of(300,310,320,330),[300,330],lut,pixels,40,20,plan)
  assert.equal(plan.hasSmooth,false)
  plan.smooth(0,Float64Array.of(300,NaN,320,330),[300,330],lut,pixels)
  assert.equal(plan.hasSmooth,true)
  assert.ok(pixels.some(v=>v===0))

  // ProjectionCache retain/clear accurately tracks byteLength and releases high-detail Float64 plans.
  const cache=new ProjectionCache()
  const highPos=new Float32Array(3*1000),lowPos=new Float32Array(3*100)
  for(let i=0;i<highPos.length;i++)highPos[i]=(i%97)/97
  for(let i=0;i<lowPos.length;i++)lowPos[i]=(i%31)/31
  const highPlan=cache.get(1,axes,highPos)
  assert.ok(highPlan.wx instanceof Float64Array&&highPlan.wy instanceof Float64Array&&highPlan.wz instanceof Float64Array)
  cache.get(2,axes,lowPos)
  assert.equal(cache.byteLength,28*(1000+100))
  cache.retain([2])
  assert.deepEqual(cache.keys,[2])
  assert.equal(cache.byteLength,28*100)
  assert.throws(()=>cache.get(1))

  // Worker projectionQueue.retain evicts stale high-detail plan and never reuses oversized out buffers.
  const requests=[],committed=[]
  let client,terminated=false,queue
  const scope={postMessage(data,options){client.onmessage({data:structuredClone(data,options)})}}
  class Port{
    constructor(){client=this}
    postMessage(data,transfer){requests.push(structuredClone(data,{transfer}))}
    terminate(){terminated=true}
  }
  const globals={window:{addEventListener(){}},self:scope,Worker:Port}
  const original=Object.fromEntries(Object.keys(globals).map(k=>[k,Object.getOwnPropertyDescriptor(globalThis,k)]))
  Object.assign(globalThis,globals)
  try{
    await server.ssrLoadModule('/frontend/recolor.worker.ts?downgrade')
    const {projectionQueue}=await server.ssrLoadModule('/frontend/mesh.ts')
    queue=projectionQueue(f)
    queue.project(highPos,f.values[0],300,r=>committed.push(r))
    scope.onmessage({data:requests.shift()})
    assert.equal(committed[0].out.length,1000)
    queue.project(lowPos,f.values[0],300,r=>committed.push(r))
    const lowReq=requests.shift()
    assert.equal(lowReq.out,undefined,'mismatched high-detail out buffer must be dropped')
    scope.onmessage({data:lowReq})
    assert.equal(committed[1].out.length,100)
    assert.equal(committed[1].meshes.length,2)
    queue.retain([lowPos])
    const retainMsg=requests.shift()
    assert.ok('retain' in retainMsg&&retainMsg.retain.length===1)
    scope.onmessage({data:retainMsg})
    // Subsequent recolor on lowPos hits the retained plan and confirms highPos was evicted in worker.
    queue.project(lowPos,f.values[0],301,r=>committed.push(r))
    const recolorReq=requests.shift()
    assert.equal(recolorReq.positions,undefined)
    assert.equal(recolorReq.out.length,100)
    scope.onmessage({data:recolorReq})
    assert.deepEqual(committed[2].meshes,retainMsg.retain)
    queue.dispose()
  }finally{
    if(!terminated)queue?.dispose()
    for(const [key,descriptor] of Object.entries(original)){
      if(descriptor)Object.defineProperty(globalThis,key,descriptor)
      else delete globalThis[key]
    }
  }
})

test('lattice releases CPU normal reference on WebGL upload while keeping position and index intact',()=>{
  const positions=new Float32Array([0,0,.5,1,0,.5,0,1,.5])
  const normals=new Float32Array([0,0,1,0,0,1,0,0,1])
  const indices=new Uint32Array([0,1,2])
  const obj=lattice({positions,normals,indices,descriptor:{domain_m:[1,1,1]},scalars:new Float32Array([300,304,308])},new T.Vector4(),f)
  const normalAttr=obj.geometry.getAttribute('normal')
  assert.equal(normalAttr.array,normals)
  normalAttr.onUploadCallback()
  assert.equal(normalAttr.array.length,0)
  assert.equal(obj.geometry.getAttribute('position').array,positions)
  assert.equal(obj.geometry.index.array,indices)
  assert.equal(normals.length,9)
  obj.geometry.dispose();obj.material.dispose()
})

test('fieldGroups releases inactive 3D vector blocks on quantity switch or tab leave while keeping temperature hot',async()=>{
  const prevWin=Object.getOwnPropertyDescriptor(globalThis,'window')
  const prevDoc=Object.getOwnPropertyDescriptor(globalThis,'document')
  const win=new EventTarget()
  win.__TM1_WORKSPACE__='groups-test'
  const doc={documentElement:{dataset:{}}}
  const nCells=12
  const edgeBytes=axes.reduce((s,a)=>s+a.byteLength,0)
  const rawBuf=new ArrayBuffer(edgeBytes+3*8*nCells)
  const rawView=new Uint8Array(rawBuf)
  const edges=[]
  let off=0
  for(const [i,a] of axes.entries()){
    edges.push({axis:'xyz'[i],offset_bytes:off})
    rawView.set(new Uint8Array(a.buffer,a.byteOffset,a.byteLength),off)
    off+=a.byteLength
  }
  const vecFields=['ucA','vcA','wcA'].map((name,i)=>{
    const at=off+8*i*nCells
    new Float64Array(rawBuf,at,nCells).fill(i+1)
    return {name,offset_bytes:at,provenance:'solver'}
  })
  let holdFieldGroup=null
  win.__TAURI_INTERNALS__={
    invoke:async(method,args)=>{
      if(method==='connect')return {hello:{desktop_physics:'hx-v1',phase_v2:true,resources_sha256:'c'.repeat(64)},workspace_id:'groups-test',generation:9,workspace_mode:'test'}
      if(method==='describe_group')return {
        format:'tm1.field-block/1',resource_id:'res-1',job_id:args.id,result_id:args.resultId,group:args.group,
        cell_shape:[3,2,2],edges,fields:vecFields,byte_length:rawBuf.byteLength
      }
      if(method==='field_group'){
        if(holdFieldGroup)await holdFieldGroup
        return rawBuf.slice(0)
      }
      return null
    }
  }
  Object.assign(globalThis,{window:win,document:doc})
  try{
    const bridge=await server.ssrLoadModule('/frontend/bridge.ts')
    await bridge.open()
    const {createGroups}=await server.ssrLoadModule('/frontend/fieldGroups.ts')
    const field3d={...f,job_id:'job-1',result_id:'res-1'}
    let refreshes=0
    const groups=createGroups(field3d,()=>{refreshes++})
    groups.vectors.set('velocity_A',[new Float64Array(12),new Float64Array(12),new Float64Array(12)])
    assert.equal(groups.vectors.size,1)
    groups.choose('temperature')
    assert.equal(groups.vectors.size,0)
    assert.equal(groups.cache.temperature,field3d)
    groups.vectors.set('velocity_B',[new Float64Array(12),new Float64Array(12),new Float64Array(12)])
    groups.releaseVectors()
    assert.equal(groups.vectors.size,0)
    assert.equal(groups.cache.temperature,field3d)
    assert.ok(refreshes>=1)

    // P7-FE-08: in-flight velocity reply after switching back to temperature must not repopulate vectors cache,
    // while still delivering values to an active probe callback.
    let release
    holdFieldGroup=new Promise(r=>{release=r})
    let sampled=null
    groups.vector(0,values=>{sampled=values})
    await new Promise(r=>setTimeout(r,15))
    groups.choose('temperature')
    assert.equal(groups.vectors.size,0)
    release()
    await new Promise(r=>setTimeout(r,20))
    assert.equal(groups.vectors.size,0,'late velocity reply must not repopulate released vectors cache')
    assert.ok(sampled&&sampled.length===3,'active probe callback still receives unpacked velocity components')
    assert.equal(sampled[0][0],1)
  }finally{
    if(prevWin)Object.defineProperty(globalThis,'window',prevWin)
    else delete globalThis.window
    if(prevDoc)Object.defineProperty(globalThis,'document',prevDoc)
    else delete globalThis.document
  }
})

test('Fields 2D slice invalidates cached DOMRect on pure translation without canvas size or DPR change',async()=>{
  const React=await import('react')
  const {createRoot}=await import('react-dom/client')

  const prevKeys=['IS_REACT_ACT_ENVIRONMENT','window','document','HTMLElement','Element','Node','HTMLIFrameElement','ResizeObserver','devicePixelRatio','matchMedia']
  const saved=Object.fromEntries(prevKeys.map(k=>[k,Object.getOwnPropertyDescriptor(globalThis,k)]))
  globalThis.IS_REACT_ACT_ENVIRONMENT=true

  const observers=[]
  class FakeRO{
    constructor(cb){this.cb=cb;this.targets=new Set();observers.push(this)}
    observe(t){this.targets.add(t)}
    disconnect(){this.targets.clear()}
    fire(target,rect){if(this.targets.has(target))this.cb([{target,contentRect:rect}])}
  }
  let rectTop=100
  const ctx2d={createImageData:(w,h)=>({data:new Uint8ClampedArray(4*w*h)}),putImageData(){}}
  class FakeNode{
    constructor(tag){
      this.tagName=tag;this.nodeType=1;this.childNodes=[];this.attrs=new Map()
      this.dataset={};this.listeners=new Map();this.ownerDocument=null;this.parentNode=null
      this.className='';this.hidden=false;this.width=0;this.height=0;this.textContent=''
      this.style={props:new Map(),setProperty(k,v){this.props.set(k,String(v))}}
    }
    get parentElement(){return this.parentNode}
    get firstElementChild(){return this.childNodes.find(n=>n.nodeType===1)??null}
    appendChild(c){c.parentNode=this;this.childNodes.push(c);return c}
    removeChild(c){const i=this.childNodes.indexOf(c);if(i>=0)this.childNodes.splice(i,1);c.parentNode=null;return c}
    insertBefore(c,ref){c.parentNode=this;const i=this.childNodes.indexOf(ref);if(i<0)this.childNodes.push(c);else this.childNodes.splice(i,0,c);return c}
    setAttribute(k,v){this.attrs.set(k,String(v));if(k==='class')this.className=String(v)}
    removeAttribute(k){this.attrs.delete(k)}
    getAttribute(k){return this.attrs.get(k)??null}
    closest(sel){
      const cls=sel.startsWith('.')?sel.slice(1):''
      for(let x=this;x;x=x.parentNode)if(cls&&x.className.split(/\s+/).includes(cls))return x
      return null
    }
    getContext(){return ctx2d}
    getBoundingClientRect(){return {left:100,top:rectTop,width:100,height:100,right:200,bottom:rectTop+100}}
    addEventListener(t,fn){(this.listeners.get(t)??this.listeners.set(t,new Set()).get(t)).add(fn)}
    removeEventListener(t,fn){this.listeners.get(t)?.delete(fn)}
    dispatchEvent(e){
      if(!e.target)e.target=this
      e.currentTarget=this
      for(const fn of this.listeners.get(e.type)??[])fn(e)
    }
  }
  const win=new EventTarget()
  win.setInterval=()=>1;win.clearInterval=()=>{}
  const doc={nodeType:9,defaultView:win,documentElement:null,activeElement:null,
    createElement:t=>Object.assign(new FakeNode(t.toUpperCase()),{ownerDocument:doc}),
    createElementNS:(_ns,t)=>Object.assign(new FakeNode(t.toUpperCase()),{ownerDocument:doc}),
    createTextNode:s=>({nodeType:3,nodeValue:s,ownerDocument:doc}),
    addEventListener(){},removeEventListener(){}}
  doc.documentElement=doc.createElement('html')
  win.document=doc;win.HTMLElement=FakeNode;win.Element=FakeNode;win.Node=FakeNode;win.HTMLIFrameElement=class extends FakeNode{}
  Object.assign(globalThis,{
    window:win,document:doc,HTMLElement:FakeNode,Element:FakeNode,Node:FakeNode,
    HTMLIFrameElement:win.HTMLIFrameElement,ResizeObserver:FakeRO,devicePixelRatio:1,
    matchMedia:()=>({matches:false,addEventListener(){},removeEventListener(){}})
  })

  const {Fields}=await server.ssrLoadModule('/frontend/Fields.tsx')
  // 2x2 2D field: y=0 -> 10 K, y=1 -> 20 K.
  const field2d={
    topology:'Gyroid',shape:[2,2],grid:{mesh_risk:{},ports:[]},
    axes:[Float64Array.of(0,.5,1),Float64Array.of(0,.5,1)],
    values:[Float64Array.of(10,20,10,20)],limits:[10,20],ranges:[[10,20]]
  }
  const groups={
    quantity:'temperature',wanted:'temperature',warning:'',
    scalar:field2d,view:{phase:0,sel:0,independent:false},
    set(){},choose(){},vector(){}
  }
  let picked=null
  const capture={current:null}
  const container=doc.createElement('div')
  const root=createRoot(container)
  const findTag=(node,tag)=>{
    if(node.tagName===tag)return node
    for(const c of node.childNodes||[]){const hit=findTag(c,tag);if(hit)return hit}
  }
  const findClass=(node,cls)=>{
    if(node.className&&node.className.split(/\s+/).includes(cls))return node
    for(const c of node.childNodes||[]){const hit=findClass(c,cls);if(hit)return hit}
  }
  const reactProps=node=>Object.entries(node).find(([k])=>k.startsWith('__reactProps$'))?.[1]

  try{
    await React.act(async()=>{
      root.render(React.createElement(Fields,{
        f:field2d,probe:null,onPick:p=>{picked=p},groups,capture
      }))
    })
    const canvas=findTag(container,'CANVAS')
    const cursor=findClass(container,'cursor')
    const body=findClass(container,'field-body')
    assert.ok(canvas&&cursor&&body)

    // Initial hover at clientY=160 with top=100 -> ry=0.4 -> y=0 -> 10 K.
    reactProps(canvas).onMouseMove({clientX:120,clientY:160,currentTarget:canvas})
    assert.equal(cursor.firstElementChild.textContent,'10.0000 K')

    // Shift layout down by 25 px (same 100x100 canvas size, same DPR=1) and fire window resize.
    rectTop=125
    win.dispatchEvent(new Event('resize'))
    reactProps(canvas).onMouseMove({clientX:120,clientY:160,currentTarget:canvas})
    assert.equal(cursor.firstElementChild.textContent,'20.0000 K','window resize must invalidate cached DOMRect on pure translation')
    reactProps(canvas).onClick({clientX:120,clientY:160,currentTarget:canvas})
    assert.equal(picked[1],1,'click reading matches hover cell after pure translation')

    // Shift layout back up by 25 px via ancestor .field-body ResizeObserver (no window resize).
    rectTop=100
    for(const ro of observers)ro.fire(body,{width:400,height:300})
    reactProps(canvas).onMouseMove({clientX:120,clientY:160,currentTarget:canvas})
    assert.equal(cursor.firstElementChild.textContent,'10.0000 K','ancestor ResizeObserver must invalidate cached DOMRect on pure translation')
  }finally{
    await React.act(async()=>{root.unmount()})
    for(const [k,desc] of Object.entries(saved)){
      if(desc)Object.defineProperty(globalThis,k,desc)
      else delete globalThis[k]
    }
  }
})
