import {test} from 'node:test'
import assert from 'node:assert/strict'
import * as T from 'three'
import {load,connect} from './fixtures/study_v1/server.mjs'
import {fixtures} from './fixtures/study_v1/mock.mjs'

const {qualityMarks,localPoint,retained,sectionFraction}=await load('study/qualityMarks.ts')
const {setClip,lattice,updateLatticeScalars,studioMaterial}=await load('geometry.ts')
const {studyScalars,cachedQuality}=await load('study/designFields.ts')
const {matchesMesh,meshRequest}=await load('mesh.ts')

test('quality marks use the local box and keep the float32 section boundary',()=>{
  const xyz=[45,6,9],domain=[.06,.03,.03],p=localPoint(xyz)
  const world=new T.Vector3(...p).addScaledVector(new T.Vector3(...domain),-.5)
  world.toArray().forEach((v,i)=>assert.ok(Math.abs(v-[.015,-.009,-.006][i])<1e-15))
  const clip=new T.Vector4()
  for(let axis=0;axis<3;axis++){
    setClip(clip,axis,domain[axis]/2)
    assert.equal(retained(p,clip),axis===2)
    setClip(clip,axis,domain[axis]*sectionFraction(axis,xyz,domain))
    assert.equal(retained(p,clip),true)
  }
  assert.equal(sectionFraction(0,[-1,0,0],domain),0)
  assert.equal(sectionFraction(1,[0,99,0],domain),1)
})
test('quality witnesses skip missing, nonfinite, out-of-box and wrong-port coordinates',()=>{
  const q={wall:{worst_xyz_mm:null,min_normal_xyz_mm:[NaN,0,0],clearance_pair_mm:[[1,2,3],[4,5,6]]},
    distortion:{checks:{period_error:{state:'warn',worst_xyz_mm:[4,2,3]},condition:{worst_xyz_mm:[0,0,31]}}},
    continuous_topology:{openings:[{side:'B',port_index:0,xyz_mm:[0,1,2]},{side:'A',port_index:0,xyz_mm:[4,2,2]},
      {side:'A',port_index:0,xyz_mm:[0,2,2]}]},
    components:{6:{A:{fragments:[{first:19,first_xyz_mm:[1,2,3],bbox_mm:[[0,1,2],[8,5,6]]}]}}}}
  const marks=qualityMarks(q,[60,30,30],[{side:'A',face:'x_min',ranges_mm:[[0,0],[1,5],[1,3]]}])
  assert.deepEqual(marks.map(m=>m.id),['clearance0','clearance1','distortion-period_error','opening-0','6-A-19-first','6-A-19-box'])
  assert.equal(marks.filter(m=>m.pair).length,2)
  assert.match(marks.at(-2).label,/首体素/)
  assert.match(marks.at(-1).label,/包围盒中心/)
  assert.deepEqual(marks.at(-1).xyz_mm,[4,3,4])
})
test('study keeps its 84-byte triangle and a reusable external scalar attribute',()=>{
  const {load:study,mesh}=fixtures()
  const grid={domain_m:study.domain_mm.map(v=>v/1000),ports:[]}
  const block=new ArrayBuffer(84),positions=new Float32Array(block,0,9),normals=new Float32Array(block,36,9)
  const indices=new Uint32Array(block,72,3)
  positions.set([0,0,0,.1,0,0,0,.04,0]);indices.set([0,1,2])
  const descriptor={...mesh,pick:study.source.pick,config_sha256:study.source.config_sha256,study_result_id:study.result_id,
    domain_m:grid.domain_m,vertex_count:3,triangle_count:1,byte_length:84}
  const field={topology:study.topology,limits:[10000000,10000000.01],axes:grid.domain_m.map(v=>Float64Array.of(0,v))}
  const source={grid,study,f:field,field:0,generation:1}
  assert.equal(meshRequest(source).source,'study')
  assert.equal(matchesMesh(descriptor,source,mesh.phase,mesh.detail),true)
  assert.equal(matchesMesh({...descriptor,byte_length:96},source,mesh.phase,mesh.detail),false)
  const data={descriptor,positions,normals,indices},clip=new T.Vector4()
  const obj=lattice(data,clip,grid)
  assert.equal(obj.geometry.hasAttribute('scalar'),false)
  obj.material.dispose()
  obj.material=studioMaterial(field,grid.domain_m,clip)
  const values=Float64Array.of(10000000.002)
  const out=updateLatticeScalars(obj,data,field,values,1e7)
  assert.equal(out[0],Math.fround(values[0]-1e7))
  assert.equal(obj.geometry.getAttribute('scalar').usage,T.DynamicDrawUsage)
  assert.equal(updateLatticeScalars(obj,data,field,values,1e7),out)
  assert.equal(obj.geometry.index.array,indices)
  assert.notEqual(out.buffer,block)
  obj.material.dispose();obj.geometry.dispose()
})
test('discard a superseded field or a different variant and reject unrelated QC',async()=>{
  const {load:study,job}=fixtures()
  study.thermal={result_sha256:'b'.repeat(64),metrics_sha256:'c'.repeat(64)}
  const source={source:'study',config_sha256:study.source.config_sha256,pick:study.source.pick,result_id:study.result_id}
  let discard=0,wrong=false
  await connect((method,args)=>{
    if(method==='study_cached_quality')return {...source,quality:{config_sha256:'0'.repeat(64)}}
    if(method==='fields'){assert.equal(args.discard,true);discard++;return new ArrayBuffer(0)}
    assert.equal(method,'describe_study_field')
    assert.equal(args.viewId,'study')
    return {...source,pick:wrong?{...source.pick,variant:'rounded'}:source.pick,...study.thermal,
      available:true,producer_job_id:job.job_id,descriptor:{resource_id:'r',job_id:job.job_id,result_id:study.result_id}}
  })
  await assert.rejects(studyScalars(study,31,{},'temperature',undefined,()=>false),/已失效/)
  wrong=true
  await assert.rejects(studyScalars(study,31,{},'temperature',undefined,()=>true),/已失效/)
  await assert.rejects(cachedQuality(study,31),/已失效/)
  assert.equal(discard,2)
})
