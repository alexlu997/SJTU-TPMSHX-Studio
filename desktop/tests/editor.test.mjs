import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
import templates from '../fixtures/templates.json' with {type:'json'}

const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {candidate}=await server.ssrLoadModule('/frontend/workbench/caseDraft.ts')
const {cloneEdit,typical,fillTypical,undoTypical,axes,clearDepth,destination,dimension,direction,firstProblem,gridKey,mergeCounts,
  numeric,startEdit,switchMode,textOf,three,windowMode}=await server.ssrLoadModule('/frontend/workbench/editorModel.ts')
const original=id=>templates.find(t=>t.id===id).config
const edit=(id='air-2d',manual=false)=>startEdit(original(id),manual)

test('SI and raw values survive inspection, errors and cancellation',()=>{
  const config=original('shanghai-2d'),before=structuredClone(config),e=startEdit(config,false)
  for(const path of ['geometry.L_dom_m','fluid_A.T_in_K','fluid_A.u_mps','fluid_A.P_in_Pa'])assert.ok(textOf(e,path))
  assert.deepEqual(e.config,before)
  numeric(e,'fluid_A.P_in_Pa',' 105.2 ')
  numeric(e,'geometry.H_dom_m','42.025')
  assert.equal(e.config.fluid_A.P_in_Pa,105200)
  assert.equal(e.config.geometry.H_dom_m,42.025/1000)
  assert.equal(e.config.fluid_A.u_mps,before.fluid_A.u_mps)
  assert.equal(e.config.fluid_A.T_in_K,before.fluid_A.T_in_K)
  for(const raw of ['1e','0','-1','1e333',' 9007199254740993 ']){
    numeric(e,'geometry.H_dom_m',raw)
    assert.equal(firstProblem(e).field,'geometry.H_dom_m')
    assert.equal(e.config.geometry.H_dom_m,42.025/1000)
  }
  assert.throws(()=>candidate({config,raw:{ta:' 9007199254740993 '}}))
  assert.deepEqual(config,before)
})

test('dimensional edits retain manual axes and require explicit reassignment',()=>{
  const e=edit('air-2d',true),c=e.config,{Nx,Ny}=c.solver
  c.bc_A.uniform_inlet_2d=true
  dimension(e,true)
  assert.ok(three(c))
  assert.equal(c.bc_A.uniform_inlet_2d,false)
  assert.equal(firstProblem(e).field,'solver.Nz')
  numeric(e,'solver.Nz','1')
  assert.ok(firstProblem(e))
  numeric(e,'solver.Nz','12')
  assert.equal(firstProblem(e).field,'geometry.Lz_m')
  numeric(e,'geometry.Lz_m','55')
  assert.equal(firstProblem(e),undefined)
  assert.deepEqual([c.solver.Nx,c.solver.Ny,c.solver.Nz],[Nx,Ny,12])
  direction(e,'A',4);direction(e,'B',5)
  windowMode(e,'A','in',true,false)
  assert.equal(c.bc_A.in_z_w,c.geometry.H_dom_m/2)
  assert.throws(()=>clearDepth(e))
  const prior=structuredClone(e)
  assert.throws(()=>dimension(e,false,{A:1}))
  assert.deepEqual(e,prior)
  dimension(e,false,{A:3,B:1})
  assert.deepEqual([c.solver.Nz,c.geometry.Lz_m,c.bc_A.dir,c.bc_B.dir,c.bc_A.in_z_w,c.bc_A.in_z_ctr],[1,.055,3,1,null,null])
  assert.throws(()=>direction(e,'B',5))
  assert.equal(e.manual,true)
})

test('full, sentinel, local, asymmetric and cross-axis ends',()=>{
  const e=edit(),a=e.config.bc_A
  a.in_w=-1;a.out_w=-1
  const copy=startEdit(e.config,false)
  numeric(copy,'geometry.H_dom_m','88')
  assert.equal(copy.config.bc_A.out_w,-1)
  windowMode(e,'A','out',false,false)
  assert.deepEqual([a.in_ctr,a.in_w,a.out_ctr,a.out_w],[.021,.042,.021,.021])
  direction(e,'A',2)
  assert.deepEqual([a.in_ctr,a.in_w,a.out_ctr,a.out_w],[.091,.182,.021,.021])
  numeric(e,'geometry.L_dom_m','30')
  assert.equal(a.in_w,.03)
  assert.equal(firstProblem(e).field,'bc_A.out_ctr')
  numeric(e,'bc_A.out_ctr','12')
  assert.equal(firstProblem(e),undefined)
  windowMode(e,'A','out',false,true)
  assert.deepEqual([a.in_w,a.out_w],[0,0])
  assert.deepEqual([0,1,2,3,4,5].map(i=>axes(i).join('')),['YZ','YZ','XZ','XZ','XY','XY'])
  const z=edit('air-3d')
  direction(z,'B',5)
  windowMode(z,'B','out',true,false)
  assert.equal(z.config.bc_B.in_z_ctr,.015)
  windowMode(z,'B','in',true,false)
  windowMode(z,'B','in',true,true)
  assert.equal(z.config.bc_B.in_z_ctr,null)
  assert.equal(z.config.bc_B.out_z_w,.015)
  numeric(z,'bc_B.out_z_w','0')
  assert.deepEqual(destination(firstProblem(z).field),{group:'ports',side:'B'})
  windowMode(z,'B','out',true,true)
  assert.equal(z.config.bc_B.out_z_w,null)
  assert.equal(firstProblem(z),undefined)
})

test('mode conversion requires a current Worker response at the original depth',()=>{
  const e=edit('shanghai-2d')
  const flows={revision:7,mass_flow_A_kg_s:.02276073333333331,mass_flow_B_kg_s:.08647227809999918,
    u_A_mps:22.058558981502337,u_B_mps:2}
  assert.throws(()=>switchMode(edit(),'A',true,flows,7))
  for(const side of ['A','B'])switchMode(e,side,true,flows,7)
  assert.equal(e.config.fluid_A.mass_flow_kg_s,flows.mass_flow_A_kg_s)
  assert.equal(e.config.fluid_B.mass_flow_kg_s,flows.mass_flow_B_kg_s)
  for(const field of ['geometry.H_dom_m','fluid_A.P_in_Pa','fluid_B.T_in_K','fluid_A.mass_flow_kg_s']){
    numeric(e,field,'25')
    assert.throws(()=>switchMode(e,'A',false,flows,8))
  }
  assert.throws(()=>clearDepth(e,undefined,8))
  const current={...flows,revision:8}
  switchMode(e,'A',false,current,8)
  assert.equal(e.config.fluid_A.u_mps,flows.u_A_mps)
  assert.equal(e.config.fluid_A.mass_flow_kg_s,null)
  numeric(e,'geometry.Lz_m','')
  assert.ok(firstProblem(e))
  clearDepth(e,current,8)
  assert.equal(e.config.fluid_B.mass_flow_kg_s,null)
  assert.equal(e.config.fluid_B.u_mps,2)
  assert.equal(e.config.geometry.Lz_m,null)
  assert.equal(firstProblem(e),undefined)
})

test('a late recommendation updates counts alone',()=>{
  const e=edit('shanghai-2d'),prior=structuredClone(e.config)
  numeric(e,'fluid_A.P_in_Pa','500')
  numeric(e,'fluid_B.T_in_K','301.125')
  numeric(e,'geometry.Lz_m','40')
  direction(e,'A',3)
  assert.equal(gridKey(e.config),gridKey(prior))
  prior.solver.Nx=211
  assert.deepEqual(mergeCounts(e.config,prior),{...e.config,solver:{...e.config.solver,Nx:211}})
  numeric(e,'geometry.k_s_W_mK','41')
  assert.notEqual(gridKey(e.config),gridKey(prior))
  dimension(e,true)
  assert.equal(e.config.solver.Nz,2)
  assert.equal(e.config.geometry.Lz_m,.04)
})

test('solver defaults are null, zero sweeps are distinct, relaxation is bounded',()=>{
  const e=edit()
  for(const [field,bad,good] of [['max_iter_simple',0,1],['max_outer_ltne',1,2],
    ['simple_velocity_relaxation',1.01,1],['ltne_enthalpy_nsweep',-1,0],['mom_tol',0,1e-8]]){
    const path='solver.'+field
    numeric(e,path,String(bad));assert.equal(firstProblem(e).field,path)
    numeric(e,path,String(good));assert.equal(firstProblem(e),undefined)
    assert.equal(e.config.solver[field],good)
    numeric(e,path,'');assert.equal(e.config.solver[field],null)
  }
  numeric(e,'solver.enthalpy_temperature_tol_K','')
  assert.ok(firstProblem(e))
})

test('only CO2 changes the shared geometry model on either side',()=>{
  for(const id of ['air-2d','air-3d']){
    const c=edit(id).config
    const tpms=gridKey(c)
    c.fluid_A.type=c.fluid_B.type='sco2'
    assert.equal(gridKey(c),tpms)
    for(const side of ['fluid_A','fluid_B']){
      c[side].type='co2'
      const co2=gridKey(c)
      assert.notEqual(co2,tpms)
      c.fluid_A.type=c.fluid_B.type='co2'
      assert.equal(gridKey(c),co2)
      c[side].type='water'
      assert.equal(gridKey(c),co2)
      c.fluid_A.type=c.fluid_B.type='sco2'
      assert.equal(gridKey(c),tpms)
    }
  }
})

test('typical inlets require a fluid change and only restore the original raw fields',()=>{
  const base=original('air-2d'),template=original('shanghai-2d'),e=edit()
  const p='fluid_B.P_in_Pa',t='fluid_B.T_in_K',other='fluid_A.u_mps'
  numeric(e,p,' 101.32500100 ')
  assert.equal(typical(e,base,p,template),undefined)
  e.config.fluid_B.type='sco2'
  const before=structuredClone(e)
  for(const field of ['geometry.tpms','fluid_A.T_in_K','fluid_B.u_mps','solver.Nz',''])
    assert.equal(typical(e,base,field,template),undefined)
  const repair=typical(e,base,p,template)
  assert.deepEqual(e,before)
  assert.match(repair.changes[0].label,/101.32500100 +→ 10,000 kPa（10 MPa）/)
  fillTypical(e,repair)
  assert.equal(e.config.fluid_B.P_in_Pa,10e6)
  assert.equal(e.config.fluid_B.T_in_K,before.config.fluid_B.T_in_K)
  numeric(e,other,'8.000')
  numeric(before,other,'8.000')
  undoTypical(e)
  assert.deepEqual(e,before)
  numeric(e,t,'1e')
  const invalid=structuredClone(e)
  fillTypical(e,typical(e,base,p,template,t))
  assert.equal(e.config.fluid_B.T_in_K,360)
  assert.equal(firstProblem(e),undefined)
  undoTypical(e)
  assert.deepEqual(e,invalid)
  e.config.fluid_B.type='co2'
  fillTypical(e,typical(e,base,'fluid_B.TP',template))
  assert.equal(e.config.fluid_B.P_in_Pa,5e6)
  assert.equal(e.config.fluid_B.T_in_K,320)
  numeric(e,p,'4950')
  assert.equal(e.undo,undefined)
})

test('all ordered fluid pairs preserve side order, controls and ports in 2D and 3D',()=>{
  const fluids=['air','water','sco2','co2']
  for(const id of ['shanghai-2d','shanghai-3d'])for(const a of fluids)for(const b of fluids){
    const e=edit(id,true),c=e.config
    c.fluid_A.type=a;c.fluid_B.type=b
    const result=candidate({config:c,raw:{}})
    assert.deepEqual(result,{...original(id),fluid_A:{...original(id).fluid_A,type:a},
      fluid_B:{...original(id).fluid_B,type:b}})
    assert.equal(e.manual,true)
  }
  const c=original('shanghai-3d')
  assert.deepEqual(candidate({config:c,raw:{nx:'200',ny:'50',nz:'50'}}),
    {...c,solver:{...c.solver,Nx:200,Ny:50,Nz:50}})
})

test('cloneEdit isolates all mutable sections without deep-cloning untouched trees',()=>{
  const cfg=structuredClone(original('shanghai-3d'))
  cfg.zones={enabled:true,nested:{items:[1,2,3]}}
  cfg.sco2_nu={custom:true}
  const base=startEdit(cfg,false)
  base.undo={side:'A',fields:[{path:'fluid_A.T_in_K',value:400}]}
  const copy=cloneEdit(base)
  assert.equal(copy.config.zones,base.config.zones)
  assert.equal(copy.config.sco2_nu,base.config.sco2_nu)
  numeric(copy,'geometry.L_dom_m','220')
  copy.config.fluid_A.type='sco2'
  copy.config.bc_A.dir=2
  copy.config.solver.Nx=99
  copy.config.flags.variable_rho_cp=!copy.config.flags.variable_rho_cp
  copy.config.extrap.allow=!copy.config.extrap.allow
  copy.errors['solver.Nx']='bad'
  copy.full['bc_A.in']=false
  copy.undo.fields.push({path:'fluid_A.P_in_Pa',value:1e6})
  assert.notEqual(copy.config.geometry.L_dom_m,base.config.geometry.L_dom_m)
  assert.notEqual(copy.config.fluid_A.type,base.config.fluid_A.type)
  assert.notEqual(copy.config.bc_A.dir,base.config.bc_A.dir)
  assert.notEqual(copy.config.solver.Nx,base.config.solver.Nx)
  assert.notEqual(copy.config.flags.variable_rho_cp,base.config.flags.variable_rho_cp)
  assert.notEqual(copy.config.extrap.allow,base.config.extrap.allow)
  assert.equal(base.errors['solver.Nx'],undefined)
  assert.equal(base.undo.fields.length,1)
})

test('constant level-set offset accepts signed finite values and changes the grid key',()=>{
  const e=edit('air-3d'),key=gridKey(e.config)
  for(const text of ['-.01','+0.002','-1e-3','0']){
    numeric(e,'geometry.delta_levelset',text)
    assert.equal(e.errors['geometry.delta_levelset'],undefined)
    assert.equal(e.config.geometry.delta_levelset,Number(text))
    assert.equal(gridKey(e.config)===key,Number(text)===0)
  }
  for(const text of ['NaN','1e999','', '-', '1,2']){
    numeric(e,'geometry.delta_levelset',text)
    assert.ok(e.errors['geometry.delta_levelset'])
    assert.equal(e.config.geometry.delta_levelset,0)
  }
})
