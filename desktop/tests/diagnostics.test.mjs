import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {summarize,isNuRangeLine,displayGate}=await server.ssrLoadModule('/frontend/diagnostics.ts')
const raw='[water Nu raw] Gyroid: Re source range (90.0, 51000.0) -; view=nu_raw, side=B, stage=main-hv, layout=real-cell(x,y), sample=array(132, 31); finite extrema across observations: min=(9.91870962430605, (0, 30)), max=(1283.8664654884528, (34, 0)) (value, index); worst single snapshot: low=70, high=0, outside=70/4092 (1.71% of sampled values); peak nonfinite in one snapshot=0/4092 (not classified inside range).'
const extrap=raw.replace('Nu raw','Nu extrap').replace('nu_raw','nu')
test('merge only equivalent observations and preserve the two input lines',()=>{
  const lines=Object.freeze([raw,extrap])
  const {reason,advice}=summarize(lines)
  for(const expected of ['B 侧','雷诺数 Re','90–51000','70/4092','1.71%','最低 9.9187','索引 0, 30'])assert.ok(reason.includes(expected),reason)
  assert.match(advice,/提高 B 侧入口流速/)
  assert.deepEqual(summarize(lines),summarize([raw]))
  for(const other of [extrap.replace('side=B','side=A'),extrap.replace('9.9187','10.1'),extrap.replace('main-hv','final')])
    assert.match(summarize([raw,other]).reason,/另有 1 项/)
  assert.equal(lines.join('\n'),raw+'\n'+extrap)
})
test('preserve high-side changes and distinguish samples from cells',()=>{
  const side=raw.replace('low=70, high=0','low=0, high=70').replace('9.91870962430605','100').replace('1283.8664654884528','53000').replace('real-cell(x,y)','source')
  assert.match(summarize([side]).reason,/采样值.*最高 53000.*34, 0/)
  assert.match(summarize([side]).advice,/降低/)
  assert.match(summarize([raw.replace('snapshot=0','snapshot=3')]).advice,/非有限/)
})
test('handle scalar drag calibration, fitted temperatures and local port diagnostics',()=>{
  const scalar='[D-F extrap] air/Gyroid; frozen sF; approved application: inlet u source range (0.3, 4.0) m/s; view=df-experimental, side=A, stage=inlet, layout=source, sample=scalar; finite extrema across observations: min=(0.1, ()), max=(0.1, ()) (value, index); worst single snapshot: low=1, high=0, outside=1/1 (100.00% of sampled values); peak nonfinite in one snapshot=0/1 (not classified inside range).'
  assert.match(summarize([scalar]).reason,/A 侧.*阻力.*0.3–4 m\/s.*1\/1/)
  assert.match(summarize(['water_density: T=[280.0, 400.0] K outside fitted range [285.0, 390.0] K — extrapolating.']).reason,/280.0–400.0 K.*285.0–390.0 K/)
  const port='Fluid A inlet covers only 2 cell(s) on x axis (width 0.82 mm). < 3 can blur the BC; widen the pipe or increase Nx.'
  assert.match(summarize([port]).reason,/A 侧入口.*0.82 mm.*2 个单元/)
  assert.match(summarize([port]).advice,/Nx/)
})
test('unknown formats or inconsistent counts give no invented diagnosis',()=>{
  for(const bad of ['other',raw.replace('1.71%','1.71.%'),raw.replace('9.9187','100.3'),raw.replace('4092','4093'),raw.replace('1.71%','1.80%'),raw.replace('0, 30','0, 31'),raw.replace('70/','71/')]){
    const result=summarize([bad])
    assert.match(result.reason,/有 1 条.*请展开/)
    assert.equal(result.advice,'')
  }
  assert.match(summarize([]).reason,/未提供/)
})
test('filter only verified finite Nu lines and keep archived gate fields unchanged',()=>{
  const warnings=Object.freeze([raw,extrap])
  for(const line of warnings)assert.ok(isNuRangeLine(line))
  const residual=[raw.replace('nu_raw','f'),raw.replace('Nu raw','f'),raw.replace('snapshot=0','snapshot=1'),
    raw.replace('70/','69/'),raw.replace('9.91870962430605','nan'),'unknown']
  for(const line of residual)assert.equal(isNuRangeLine(line),false)
  const gate=displayGate(true,true,true,false,'rejected',[...warnings,...residual])
  assert.equal(gate.status,'eligible')
  assert.ok(gate.applicability&&gate.ok)
  assert.deepEqual(gate.lines,residual)
  assert.deepEqual(displayGate(true,true,true,false,'rejected',warnings).lines,[])
  for(const args of [[false,true,true,false],[true,false,true,false],[true,true,null,false],[true,true,true,null]]){
    const bad=displayGate(...args,'rejected',warnings)
    assert.equal(bad.status,'rejected')
    assert.equal(bad.ok,false)
    assert.equal(bad.lines,warnings)
  }
  assert.equal(displayGate(true,true,true,false,'unverified').status,'unverified')
})
test('prioritize other causes and leave all original warnings available for copy',()=>{
  const prop='water_density: T=[280.0, 400.0] K outside fitted range [285.0, 390.0] K — extrapolating.'
  const mixed=Object.freeze([raw,extrap,prop])
  assert.deepEqual(summarize(mixed),summarize([prop]))
  assert.match(summarize([raw,'unknown']).reason,/请展开/)
  assert.match(summarize([raw],['applicability','model_scope']).reason,/模型适用域未获确认/)
  assert.match(summarize([raw,raw.replace('snapshot=0','snapshot=1')]).reason,/非有限/)
  assert.deepEqual(displayGate(false,true,true,false,'rejected',mixed).lines,[raw,extrap,prop])
})
